#!/usr/bin/env python3
"""
git-sqlite: Manage SQLite .db files in Git like ordinary source code files.

Zero external dependencies (Python 3 standard library only).

Supports two modes:
  1. filter (Recommended for PRs/GitHub/GitLab/Azure DevOps):
     Git clean/smudge filters store a canonical, deterministic SQL text dump
     in Git (enabling native PR diffs, blame, reviews, and auto-merges), while
     keeping a genuine binary SQLite .db file in your working directory.

  2. binary (Local-only diffs & merges):
     Git stores the binary .db file as-is, and uses a custom textconv diff
     driver + 3-way SQLite merge driver locally.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

SQLITE_MAGIC = b"SQLite format 3\x00"
DUMP_HEADER = "-- git-sqlite canonical dump v1"
DB_EXTENSIONS = {".db", ".sqlite", ".sqlite3"}
CONFLICT_MARKER_RE = re.compile(rb"^(?:<{7}(?: |$)|={7}\r?$|>{7}(?: |$))", re.MULTILINE)
EXPLICIT_TX_RE = re.compile(
    r"^\s*BEGIN(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?(?:\s+TRANSACTION)?\s*;",
    re.IGNORECASE | re.MULTILINE,
)
VIRTUAL_TABLE_RE = re.compile(
    r"^\s*CREATE\s+VIRTUAL\s+TABLE\b.*?\bUSING\s+(\w+)", re.IGNORECASE | re.DOTALL
)
CONTENTLESS_FTS_RE = re.compile(r"\bcontent\s*=\s*(?:''|\"\")", re.IGNORECASE)


# ---------------------------------------------------------------------------
# SQLite canonical serialization (DB -> SQL) & deserialization (SQL -> DB)
# ---------------------------------------------------------------------------

def quote_ident(name: str) -> str:
    """Safely quote a SQLite identifier."""
    return '"' + name.replace('"', '""') + '"'


def format_sql_value(value: object) -> str:
    """
    Convert a Python value returned by sqlite3 into a lossless, single-line
    SQLite SQL literal.
    """
    t = type(value)
    if t is str:
        if "\n" not in value and "\r" not in value and "\x00" not in value:
            return "'" + value.replace("'", "''") + "'"
        return _format_sql_string(value)
    if t is int:
        return str(value)
    if value is None:
        return "NULL"
    if t is float:
        if value != value:  # NaN
            return "NULL"
        if value == float("inf"):
            return "9e999"
        if value == float("-inf"):
            return "-9e999"
        return repr(value)
    if t is bytes:
        return f"X'{value.hex()}'"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytearray, memoryview)):
        return f"X'{bytes(value).hex()}'"
    if isinstance(value, str):
        return _format_sql_string(value)
    raise TypeError(f"Unsupported SQLite value type: {type(value)!r}")


def _format_sql_string(text: str) -> str:
    """
    Format a string as a single-line SQLite expression, preserving \\r, \\n,
    and \\0 losslessly via char(...) concatenation so every INSERT stays on
    exactly one line.
    """
    if "\n" not in text and "\r" not in text and "\x00" not in text:
        return "'" + text.replace("'", "''") + "'"

    parts: List[str] = []
    buf: List[str] = []

    def flush_buf() -> None:
        if buf:
            chunk = "".join(buf).replace("'", "''")
            parts.append(f"'{chunk}'")
            buf.clear()

    for ch in text:
        if ch in ("\r", "\n", "\x00"):
            flush_buf()
            parts.append(f"char({ord(ch)})")
        else:
            buf.append(ch)
    flush_buf()

    return " || ".join(parts) if parts else "''"


def _normalize_ddl(sql: str) -> str:
    """Normalize DDL whitespace and ensure a single trailing semicolon."""
    lines = [line.rstrip() for line in sql.replace("\r\n", "\n").replace("\r", "\n").strip().splitlines()]
    normalized = "\n".join(lines).rstrip(";")
    return normalized + ";"


def _get_table_columns_and_pk(conn: sqlite3.Connection, table_name: str) -> Tuple[List[str], List[str]]:
    """
    Return (insertable_columns, pk_columns_in_order) for a table.
    Excludes generated columns (hidden == 2 virtual, hidden == 3 stored)
    via PRAGMA table_xinfo so INSERT statements always succeed.
    """
    q_table = quote_ident(table_name)
    rows = conn.execute(f"PRAGMA table_xinfo({q_table})").fetchall()
    insertable: List[str] = []
    pk_pairs: List[Tuple[int, str]] = []

    for row in rows:
        # cid, name, type, notnull, dflt_value, pk, hidden
        col_name = row[1]
        pk_index = row[5]
        hidden = row[6]
        if hidden == 0:
            insertable.append(col_name)
            if pk_index > 0:
                pk_pairs.append((pk_index, col_name))

    pk_pairs.sort(key=lambda item: item[0])
    pk_cols = [col for _, col in pk_pairs]
    return insertable, pk_cols


def _find_shadow_tables(
    conn: sqlite3.Connection, tables: Sequence[Tuple[str, str]]
) -> set:
    """
    Return the names of the shadow tables owned by virtual tables
    (FTS3/4/5, R*Tree, ...). Uses PRAGMA table_list (SQLite >= 3.37), falling
    back to re-creating each virtual table in a scratch in-memory database and
    recording which extra tables it creates.
    """
    virtual = [(name, sql) for name, sql in tables if VIRTUAL_TABLE_RE.match(sql)]
    if not virtual:
        return set()

    # Older SQLite versions silently ignore unknown PRAGMAs, so check the version.
    if sqlite3.sqlite_version_info >= (3, 37, 0):
        try:
            rows = conn.execute("PRAGMA main.table_list").fetchall()
            return {row[1] for row in rows if row[2] == "shadow"}
        except sqlite3.DatabaseError:
            pass

    shadows: set = set()
    for _, vt_sql in virtual:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute(vt_sql)
            created = probe.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            shadows.update(name for (name,) in created)
        except sqlite3.DatabaseError:
            pass  # Module unavailable: nothing we can learn here
        finally:
            probe.close()
    return shadows - {name for name, _ in virtual}


def _dump_virtual_table_rows(
    conn: sqlite3.Connection, table_name: str, table_sql: str, out: List[str]
) -> None:
    """
    Dump the logical rows of a virtual table as INSERT statements (ordered by
    rowid) so reloading rebuilds its index deterministically.
    """
    match = VIRTUAL_TABLE_RE.match(table_sql)
    module = match.group(1).lower() if match else ""

    if module.startswith("fts") and CONTENTLESS_FTS_RE.search(table_sql):
        raise ValueError(
            f"Contentless full-text table {table_name!r} (content='') is not supported: "
            f"its indexed text cannot be read back, so it cannot be stored as SQL."
        )

    q_table = quote_ident(table_name)
    cols = [
        row[1]
        for row in conn.execute(f"PRAGMA table_xinfo({q_table})").fetchall()
        if row[6] == 0
    ]
    # R*Tree's first column already *is* the rowid; other modules expose it apart.
    if not module.startswith("rtree"):
        cols = ["rowid", *cols]
    if not cols:
        return

    col_list = ", ".join(c if c == "rowid" else quote_ident(c) for c in cols)
    cursor = conn.execute(f"SELECT {col_list} FROM {q_table} ORDER BY rowid")
    prefix = f"INSERT INTO {q_table} ({col_list}) VALUES ("
    first_batch = True
    while True:
        rows = cursor.fetchmany(5000)
        if not rows:
            break
        if first_batch:
            out.append("")
            first_batch = False
        out.extend(f"{prefix}{', '.join(format_sql_value(v) for v in row)});" for row in rows)


def _dump_connection(conn: sqlite3.Connection, include_sequence: bool = False) -> str:
    """Dump an open SQLite connection into canonical, deterministic SQL text."""
    out: List[str] = [DUMP_HEADER]

    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    application_id = conn.execute("PRAGMA application_id").fetchone()[0]

    out.append("PRAGMA foreign_keys = OFF;")
    if user_version:
        out.append(f"PRAGMA user_version = {int(user_version)};")
    if application_id:
        out.append(f"PRAGMA application_id = {int(application_id)};")
    out.append("")

    # 1. Tables + deterministic sorted rows
    tables = conn.execute(
        """
        SELECT name, sql
        FROM sqlite_master
        WHERE type = 'table'
          AND sql IS NOT NULL
          AND lower(substr(name, 1, 7)) <> 'sqlite_'
        ORDER BY name ASC
        """
    ).fetchall()

    shadow_tables = _find_shadow_tables(conn, tables)

    for table_name, table_sql in tables:
        # Shadow tables (e.g. FTS5 docs_data, R*Tree rt_node) are created and
        # filled by their virtual table: dumping them would break the reload.
        if table_name in shadow_tables:
            continue

        out.append("-- ============================================================================")
        out.append(f"-- TABLE: {table_name}")
        out.append("-- ============================================================================")
        out.append(_normalize_ddl(table_sql))

        if VIRTUAL_TABLE_RE.match(table_sql):
            _dump_virtual_table_rows(conn, table_name, table_sql, out)
            out.append("")
            continue

        insertable_cols, pk_cols = _get_table_columns_and_pk(conn, table_name)
        if insertable_cols:
            q_table = quote_ident(table_name)
            q_cols = [quote_ident(c) for c in insertable_cols]
            col_list = ", ".join(q_cols)

            if pk_cols:
                order_cols = [quote_ident(c) for c in pk_cols]
            else:
                order_cols = q_cols

            order_clause = ", ".join(order_cols)
            query = f"SELECT {col_list} FROM {q_table} ORDER BY {order_clause}"
            cursor = conn.execute(query)

            prefix = f"INSERT INTO {q_table} ({col_list}) VALUES ("
            fmt = format_sql_value
            out_extend = out.extend
            first_batch = True
            while True:
                rows = cursor.fetchmany(5000)
                if not rows:
                    break
                if first_batch:
                    out.append("")
                    first_batch = False
                out_extend(
                    f"{prefix}{', '.join(fmt(v) for v in row)});"
                    for row in rows
                )

        out.append("")

    # Optional: sqlite_sequence (omitted by default to avoid spurious merge conflicts)
    if include_sequence:
        has_seq = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        ).fetchone()
        if has_seq:
            seq_rows = conn.execute(
                "SELECT name, seq FROM sqlite_sequence ORDER BY name ASC"
            ).fetchall()
            if seq_rows:
                out.append("-- ============================================================================")
                out.append("-- SEQUENCES")
                out.append("-- ============================================================================")
                for seq_name, seq_val in seq_rows:
                    out.append(
                        f"DELETE FROM sqlite_sequence WHERE name = {format_sql_value(seq_name)};"
                    )
                    out.append(
                        f"INSERT INTO sqlite_sequence (name, seq) VALUES ({format_sql_value(seq_name)}, {int(seq_val)});"
                    )
                out.append("")

    # 2. Views
    views = conn.execute(
        """
        SELECT name, sql
        FROM sqlite_master
        WHERE type = 'view'
          AND sql IS NOT NULL
        ORDER BY name ASC
        """
    ).fetchall()
    if views:
        out.append("-- ============================================================================")
        out.append("-- VIEWS")
        out.append("-- ============================================================================")
        for _, view_sql in views:
            out.append(_normalize_ddl(view_sql))
        out.append("")

    # 3. Indexes
    indexes = conn.execute(
        """
        SELECT name, sql
        FROM sqlite_master
        WHERE type = 'index'
          AND sql IS NOT NULL
          AND lower(substr(name, 1, 7)) <> 'sqlite_'
        ORDER BY name ASC
        """
    ).fetchall()
    if indexes:
        out.append("-- ============================================================================")
        out.append("-- INDEXES")
        out.append("-- ============================================================================")
        for _, index_sql in indexes:
            out.append(_normalize_ddl(index_sql))
        out.append("")

    # 4. Triggers (created last so they don't fire during data load)
    triggers = conn.execute(
        """
        SELECT name, sql
        FROM sqlite_master
        WHERE type = 'trigger'
          AND sql IS NOT NULL
        ORDER BY name ASC
        """
    ).fetchall()
    if triggers:
        out.append("-- ============================================================================")
        out.append("-- TRIGGERS")
        out.append("-- ============================================================================")
        for _, trigger_sql in triggers:
            out.append(_normalize_ddl(trigger_sql))
        out.append("")

    out.append("PRAGMA foreign_keys = ON;")
    return "\n".join(out) + "\n"


def is_sqlite_binary(data: bytes) -> bool:
    """Return True if data begins with the 16-byte SQLite 3 binary header."""
    return len(data) >= len(SQLITE_MAGIC) and data[: len(SQLITE_MAGIC)] == SQLITE_MAGIC


def has_conflict_markers(data: bytes) -> bool:
    """Return True if data contains Git merge conflict markers at start of lines."""
    return bool(CONFLICT_MARKER_RE.search(data))


def dump_db_file(db_path: Path, include_sequence: bool = False) -> str:
    """Dump a SQLite database file on disk to canonical SQL text."""
    # Open in read-only mode via URI if file exists; avoids modifying mtime or creating files
    resolved = db_path.resolve()
    if resolved.stat().st_size == 0:
        return ""

    # Check if the file is actually SQL text (e.g., not hydrated yet)
    with open(resolved, "rb") as f:
        header = f.read(16)
    if not is_sqlite_binary(header):
        return resolved.read_text(encoding="utf-8")

    # Note: connect normally (read-only URI) so WAL journals are respected if present
    uri = resolved.as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError:
        # Fallback if WAL exists on read-only path and SQLite requires immutable/copy
        conn = sqlite3.connect(str(resolved))
    try:
        return _dump_connection(conn, include_sequence=include_sequence)
    finally:
        conn.close()


def dump_db_bytes(db_bytes: bytes, include_sequence: bool = False) -> str:
    """Dump raw binary SQLite bytes to canonical SQL text."""
    if not db_bytes:
        return ""
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp.write(db_bytes)
            tmp_path = Path(tmp.name)
        conn = sqlite3.connect(str(tmp_path))
        try:
            return _dump_connection(conn, include_sequence=include_sequence)
        finally:
            conn.close()
    finally:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _execute_sql_fast(
    conn: sqlite3.Connection, sql_text: str, *, is_memory: bool = False
) -> None:
    """
    Execute a SQL dump script inside a single transaction with fast temporary
    build pragmas (eliminates per-INSERT fsync overhead without changing the
    resulting database file format or safety).
    """
    if not sql_text.strip():
        return

    # Must be set outside any transaction so FK checks stay disabled during load
    conn.execute("PRAGMA foreign_keys = OFF;")
    if not is_memory:
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA journal_mode = MEMORY;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -64000;")

    if EXPLICIT_TX_RE.search(sql_text):
        script = sql_text
    else:
        script = "BEGIN TRANSACTION;\n" + sql_text + "\nCOMMIT;\n"

    conn.executescript(script)
    conn.commit()

    if not is_memory:
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.execute("PRAGMA synchronous = FULL;")


def load_sql_to_db_file(sql_text: str, dest_path: Path) -> None:
    """
    Build a binary SQLite database at dest_path from SQL text atomically.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".db.tmp", dir=str(dest_path.parent), delete=False
        ) as tmp:
            tmp_path = Path(tmp.name)

        conn = sqlite3.connect(str(tmp_path))
        try:
            _execute_sql_fast(conn, sql_text, is_memory=False)
        finally:
            conn.close()

        os.replace(str(tmp_path), str(dest_path))
    except Exception:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def load_sql_to_db_bytes(sql_text: str) -> bytes:
    """Build a binary SQLite database from SQL text and return its raw bytes."""
    if not sql_text.strip():
        return b""
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        conn = sqlite3.connect(str(tmp_path))
        try:
            _execute_sql_fast(conn, sql_text, is_memory=False)
        finally:
            conn.close()

        return tmp_path.read_bytes()
    finally:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def canonicalize_sql(sql_text: str, include_sequence: bool = False) -> str:
    """
    Validate SQL text by loading it into an in-memory SQLite database
    and re-dumping it in canonical form.
    """
    if not sql_text.strip():
        return ""
    conn = sqlite3.connect(":memory:")
    try:
        _execute_sql_fast(conn, sql_text, is_memory=True)
        return _dump_connection(conn, include_sequence=include_sequence)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Git filter / diff / merge commands
# ---------------------------------------------------------------------------

def cmd_clean(args: argparse.Namespace) -> int:
    """
    Git clean filter: Working Tree -> Git Index.
    Converts binary SQLite .db to canonical LF SQL text.
    Also handles resolved SQL text gracefully (validates & re-canonicalizes).
    """
    data = sys.stdin.buffer.read()
    if not data:
        return 0

    # Warn if a non-empty WAL file exists alongside the file being cleaned
    if args.file:
        wal_path = Path(f"{args.file}-wal")
        if wal_path.exists() and wal_path.stat().st_size > 0:
            sys.stderr.write(
                f"[git-sqlite] WARNING: Non-empty WAL file detected ({wal_path}). "
                f"Checkpoint or close connections to ensure all changes are committed.\n"
            )

    if is_sqlite_binary(data):
        try:
            sql_text = dump_db_bytes(data, include_sequence=args.include_sequence)
        except Exception as exc:
            # Same policy as below: keep Git usable, let `verify` block the commit.
            sys.stderr.write(
                f"[git-sqlite] ERROR: cannot dump {args.file or 'stdin'} to SQL ({exc}); "
                f"storing the binary file as-is. Commits are blocked by `git_sqlite.py verify`.\n"
            )
            sys.stdout.buffer.write(data)
            return 0
        sys.stdout.buffer.write(sql_text.encode("utf-8"))
        return 0

    # Not a binary SQLite file -> likely SQL text (e.g., after conflict resolution)
    if has_conflict_markers(data):
        # Preserve conflict markers untouched
        sys.stdout.buffer.write(data.replace(b"\r\n", b"\n"))
        return 0

    sql_in: Optional[str] = None
    try:
        sql_in = data.decode("utf-8")
        canonical = canonicalize_sql(sql_in, include_sequence=args.include_sequence)
        sys.stdout.buffer.write(canonical.encode("utf-8"))
        return 0
    except Exception as exc:
        # Never fail here: a failing clean filter breaks `git status`, `git diff`
        # and `git stash` for the whole repository. Invalid content is stored
        # as-is and rejected at commit time by `verify` (pre-commit hooks / CI).
        sys.stderr.write(
            f"[git-sqlite] ERROR: {args.file or 'stdin'} is not a valid SQLite database "
            f"or SQL dump ({exc}). Fix it before committing (commits are blocked by "
            f"`git_sqlite.py verify`).\n"
        )
        # Normalize line endings of text only; keep unknown binary content intact.
        sys.stdout.buffer.write(data.replace(b"\r\n", b"\n") if sql_in is not None else data)
        return 0


def cmd_smudge(args: argparse.Namespace) -> int:
    """
    Git smudge filter: Git Index -> Working Tree.
    Reconstructs a binary SQLite .db file from canonical SQL text.
    Passes through legacy binary .db blobs and conflicted SQL safely.
    """
    data = sys.stdin.buffer.read()
    if not data:
        return 0

    # Legacy commit that already stored a binary SQLite file -> pass through
    if is_sqlite_binary(data):
        sys.stdout.buffer.write(data)
        return 0

    # Conflicted SQL text -> pass through so user can resolve markers
    if has_conflict_markers(data):
        sys.stdout.buffer.write(data)
        return 0

    try:
        sql_text = data.decode("utf-8")
        db_bytes = load_sql_to_db_bytes(sql_text)
        sys.stdout.buffer.write(db_bytes)
        return 0
    except Exception as exc:
        sys.stderr.write(
            f"[git-sqlite] WARNING in smudge filter ({args.file or 'stdin'}): "
            f"could not build binary DB ({exc}); passing content through as-is. "
            f"Fix the SQL in this file, then `git add` it.\n"
        )
        sys.stdout.buffer.write(data)
        return 0


def cmd_textconv(args: argparse.Namespace) -> int:
    """Git diff textconv driver: prints canonical SQL for a .db file."""
    path = Path(args.file)
    if not path.exists():
        return 0
    sql_text = dump_db_file(path, include_sequence=args.include_sequence)
    sys.stdout.buffer.write(sql_text.encode("utf-8"))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    """
    Git custom 3-way merge driver (for binary mode):
      merge <base> <ours> <theirs> [path]
    Dumps all 3 DBs to canonical SQL, runs `git merge-file`, and rebuilds
    the merged binary SQLite DB into <ours>.
    """
    base_path = Path(args.base)
    ours_path = Path(args.ours)
    theirs_path = Path(args.theirs)
    display_name = args.path or str(ours_path)

    with tempfile.TemporaryDirectory(prefix="git-sqlite-merge-") as tmpdir:
        tmp = Path(tmpdir)
        base_sql = tmp / "base.sql"
        ours_sql = tmp / "ours.sql"
        theirs_sql = tmp / "theirs.sql"

        base_sql.write_text(
            dump_db_file(base_path, include_sequence=args.include_sequence),
            encoding="utf-8",
            newline="\n",
        )
        ours_sql.write_text(
            dump_db_file(ours_path, include_sequence=args.include_sequence),
            encoding="utf-8",
            newline="\n",
        )
        theirs_sql.write_text(
            dump_db_file(theirs_path, include_sequence=args.include_sequence),
            encoding="utf-8",
            newline="\n",
        )

        result = subprocess.run(
            [
                "git",
                "merge-file",
                "-L",
                f"OURS ({display_name})",
                "-L",
                f"BASE ({display_name})",
                "-L",
                f"THEIRS ({display_name})",
                str(ours_sql),
                str(base_sql),
                str(theirs_sql),
            ],
            capture_output=True,
            text=True,
        )

        merged_sql = ours_sql.read_text(encoding="utf-8")

        if result.returncode == 0:
            try:
                load_sql_to_db_file(merged_sql, ours_path)
                return 0
            except Exception as exc:
                sys.stderr.write(
                    f"[git-sqlite] Auto-merged SQL for {display_name} failed SQLite validation: {exc}\n"
                    f"Writing SQL to {ours_path} for manual resolution.\n"
                )
                ours_path.write_text(merged_sql, encoding="utf-8", newline="\n")
                return 1

        # Merge conflict -> write SQL with conflict markers into ours_path
        ours_path.write_text(merged_sql, encoding="utf-8", newline="\n")
        sys.stderr.write(
            f"[git-sqlite] Conflict in {display_name}. Resolve the SQL conflict markers, "
            f"then run: python git_sqlite.py hydrate \"{display_name}\" && git add \"{display_name}\"\n"
        )
        return 1


def _find_tracked_db_files(repo_root: Path) -> List[Path]:
    """Find Git-tracked .db / .sqlite / .sqlite3 files in repo_root."""
    res = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(repo_root),
        capture_output=True,
        check=True,
    )
    paths: List[Path] = []
    for raw in res.stdout.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        p = repo_root / rel
        if p.suffix.lower() in DB_EXTENSIONS and p.exists():
            paths.append(p)
    return paths


def _refresh_git_index_if_unchanged(repo_root: Path, path: Path) -> None:
    """
    After hydrating a working-tree SQL file into a binary SQLite file, its raw
    byte size changes (e.g. 1 KB SQL -> 12 KB .db), even though its cleaned OID
    is identical to the Git index. Refresh the index stat cache via `git add`
    ONLY when the cleaned blob OID already matches the index entry exactly.
    """
    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return

    idx_oid = subprocess.run(
        ["git", "rev-parse", f":{rel}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if idx_oid.returncode != 0:
        return

    wt_oid = subprocess.run(
        ["git", "hash-object", f"--path={rel}", "--filters", str(path)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if wt_oid.returncode != 0:
        return

    if idx_oid.stdout.strip() == wt_oid.stdout.strip():
        subprocess.run(
            ["git", "add", "--", rel],
            cwd=str(repo_root),
            capture_output=True,
        )


def cmd_hydrate(args: argparse.Namespace) -> int:
    """
    Convert any SQL-text .db files in the working tree into real binary SQLite .db files.
    Skips files that are already binary SQLite or still have conflict markers.
    """
    repo_root = _get_git_root()
    if args.files:
        targets = [Path(f) for f in args.files]
    else:
        if not repo_root:
            sys.stderr.write("[git-sqlite] Not inside a Git repository and no files specified.\n")
            return 1
        targets = _find_tracked_db_files(repo_root)

    errors = 0
    hydrated = 0
    for path in targets:
        if not path.exists():
            sys.stderr.write(f"[git-sqlite] File not found: {path}\n")
            errors += 1
            continue
        raw = path.read_bytes()
        if not raw or is_sqlite_binary(raw):
            continue
        if has_conflict_markers(raw):
            sys.stderr.write(f"[git-sqlite] Skipping {path}: unresolved conflict markers remain.\n")
            errors += 1
            continue
        try:
            sql_text = raw.decode("utf-8")
            load_sql_to_db_file(sql_text, path)
            if repo_root:
                _refresh_git_index_if_unchanged(repo_root, path)
            hydrated += 1
            if not args.quiet:
                print(f"[git-sqlite] Hydrated {path} -> binary SQLite")
        except Exception as exc:
            sys.stderr.write(f"[git-sqlite] Failed to hydrate {path}: {exc}\n")
            errors += 1

    if not args.quiet and hydrated == 0 and errors == 0 and args.files:
        print("[git-sqlite] All specified files are already binary SQLite.")
    return 1 if errors else 0


def cmd_check(args: argparse.Namespace) -> int:
    """
    Verify that .db files in the working tree are real binary SQLite files
    (useful in CI or a .NET PreBuild target).
    """
    if args.files:
        targets = [Path(f) for f in args.files]
    else:
        repo_root = _get_git_root()
        if not repo_root:
            sys.stderr.write("[git-sqlite] Not inside a Git repository and no files specified.\n")
            return 1
        targets = _find_tracked_db_files(repo_root)

    not_binary: List[Path] = []
    for path in targets:
        if not path.exists():
            continue
        raw = path.read_bytes()
        if raw and not is_sqlite_binary(raw):
            not_binary.append(path)

    if not_binary:
        sys.stderr.write("[git-sqlite] The following database files are NOT hydrated binary SQLite files:\n")
        for p in not_binary:
            sys.stderr.write(f"  - {p}\n")
        sys.stderr.write(
            "Run `python tools/git-sqlite/git_sqlite.py install` (or `hydrate`) to rebuild them.\n"
        )
        return 1

    if not args.quiet:
        print(f"[git-sqlite] OK ({len(targets)} database file(s) verified as binary SQLite).")
    return 0


def verify_sql_blob(
    data: bytes, include_sequence: bool = False, check_foreign_keys: bool = True
) -> List[str]:
    """
    Validate a database blob as stored in Git (canonical SQL in filter mode).
    Returns a list of human-readable problems (empty when the blob is valid).
    """
    if not data:
        return []
    if is_sqlite_binary(data):
        return [
            "stored as a raw binary SQLite file instead of canonical SQL "
            "(re-stage it with `git add --renormalize .` once git-sqlite is installed)"
        ]
    if has_conflict_markers(data):
        return ["contains unresolved merge conflict markers"]
    try:
        sql_text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["is neither a binary SQLite database nor UTF-8 SQL text"]

    conn = sqlite3.connect(":memory:")
    try:
        try:
            _execute_sql_fast(conn, sql_text, is_memory=True)
        except Exception as exc:
            return [f"does not load into SQLite: {exc}"]

        problems: List[str] = []
        if check_foreign_keys:
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                details = ", ".join(
                    f"{table} rowid {rowid} -> {parent}" for table, rowid, parent, _ in violations[:5]
                )
                more = f" (+{len(violations) - 5} more)" if len(violations) > 5 else ""
                problems.append(
                    f"{len(violations)} foreign key violation(s): {details}{more}"
                )
        if not problems and _dump_connection(conn, include_sequence=include_sequence) != sql_text:
            problems.append(
                "is not in canonical git-sqlite form "
                "(re-stage it with `git add` while git-sqlite is installed)"
            )
        return problems
    finally:
        conn.close()


def cmd_verify(args: argparse.Namespace) -> int:
    """
    Validate the database blobs stored in Git: either the staged ones
    (pre-commit / pre-merge-commit hooks) or those of a revision (CI).
    Catches merges that are clean as text but produce an invalid database
    (duplicate UNIQUE values, broken foreign keys, ...).
    """
    repo_root = _get_git_root()
    if not repo_root:
        sys.stderr.write("[git-sqlite] Not inside a Git repository.\n")
        return 1

    def git_bytes(*git_args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *git_args], cwd=str(repo_root), capture_output=True)

    if args.files:
        paths = []
        for f in args.files:
            try:
                paths.append(Path(f).resolve().relative_to(repo_root.resolve()).as_posix())
            except ValueError:
                sys.stderr.write(f"[git-sqlite] {f} is outside the repository.\n")
                return 1
    else:
        if args.staged:
            if git_bytes("rev-parse", "--verify", "-q", "HEAD").returncode == 0:
                listing = git_bytes("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR", "HEAD")
            else:
                listing = git_bytes("ls-files", "-z")
        else:
            listing = git_bytes("ls-tree", "-r", "-z", "--name-only", args.rev)
        if listing.returncode != 0:
            sys.stderr.write(listing.stderr.decode("utf-8", errors="replace"))
            return 1
        paths = [
            raw.decode("utf-8", errors="surrogateescape")
            for raw in listing.stdout.split(b"\x00")
            if raw and Path(raw.decode("utf-8", errors="surrogateescape")).suffix.lower() in DB_EXTENSIONS
        ]

    invalid = 0
    for rel in paths:
        spec = f":{rel}" if args.staged else f"{args.rev}:{rel}"
        blob = git_bytes("cat-file", "blob", spec)
        if blob.returncode != 0:
            continue  # Not staged / not present in that revision
        problems = verify_sql_blob(
            blob.stdout,
            include_sequence=args.include_sequence,
            check_foreign_keys=not args.no_foreign_keys,
        )
        if problems:
            invalid += 1
            for problem in problems:
                sys.stderr.write(f"[git-sqlite] INVALID {rel}: {problem}\n")

    if invalid:
        where = "staged" if args.staged else f"in {args.rev}"
        sys.stderr.write(f"[git-sqlite] {invalid} database file(s) {where} are invalid.\n")
        if args.staged:
            sys.stderr.write(
                "[git-sqlite] Commit blocked. Edit the SQL in the file(s) above, `git add` them "
                "and commit again (during a merge you can also run `git merge --abort`).\n"
            )
        return 1

    if not args.quiet:
        print(f"[git-sqlite] OK ({len(paths)} database file(s) verified).")
    return 0


def cmd_dump(args: argparse.Namespace) -> int:
    """Standalone dump: .db -> canonical SQL."""
    sql_text = dump_db_file(Path(args.input), include_sequence=args.include_sequence)
    if args.output:
        Path(args.output).write_text(sql_text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.buffer.write(sql_text.encode("utf-8"))
    return 0


def cmd_load(args: argparse.Namespace) -> int:
    """Standalone load: SQL -> binary .db."""
    sql_text = Path(args.input).read_text(encoding="utf-8")
    load_sql_to_db_file(sql_text, Path(args.output))
    return 0


# ---------------------------------------------------------------------------
# Installer for existing or new Git repositories
# ---------------------------------------------------------------------------

def _get_git_root(cwd: Optional[Path] = None) -> Optional[Path]:
    res = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return Path(res.stdout.strip())


def _run_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _format_cmd_path(path: Path) -> str:
    """Format a path with forward slashes for Git's POSIX sh on Windows/Unix."""
    return str(path.resolve()).replace("\\", "/")


def _ensure_lines_in_file(path: Path, header_comment: str, lines: Sequence[str]) -> bool:
    """Append missing configuration lines to a file (.gitattributes / .gitignore)."""
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    existing_lines = {line.strip() for line in existing.splitlines()}
    missing = [line for line in lines if line.strip() not in existing_lines]
    if not missing:
        return False

    parts = [existing.rstrip("\n")] if existing.strip() else []
    if parts:
        parts.append("")
    parts.append(header_comment)
    parts.extend(missing)
    path.write_text("\n".join(parts) + "\n", encoding="utf-8", newline="\n")
    return True


def _install_git_hook(
    git_dir: Path, hook_name: str, command: str, marker: str = "# git-sqlite-auto-hydrate"
) -> None:
    """Install or append an idempotent hook snippet in .git/hooks/<hook_name>."""
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / hook_name

    snippet = f"\n{marker}\n{command}\n"
    if hook_path.exists():
        content = hook_path.read_text(encoding="utf-8")
        if marker in content:
            return
        hook_path.write_text(content.rstrip("\n") + "\n" + snippet, encoding="utf-8", newline="\n")
    else:
        hook_path.write_text("#!/bin/sh\n" + snippet, encoding="utf-8", newline="\n")

    try:
        current_mode = hook_path.stat().st_mode
        hook_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass


def cmd_install(args: argparse.Namespace) -> int:
    """
    Configure Git in the target repository to handle SQLite .db files cleanly.
    """
    target_dir = Path(args.repo).resolve() if args.repo else Path.cwd()
    repo_root = _get_git_root(target_dir)
    if not repo_root:
        sys.stderr.write(f"[git-sqlite] ERROR: {target_dir} is not inside a Git repository.\n")
        return 1

    git_dir_res = _run_git(["rev-parse", "--git-dir"], cwd=repo_root)
    git_dir = (repo_root / git_dir_res.stdout.strip()).resolve()

    script_src = Path(__file__).resolve()
    if args.copy_into_repo:
        dest = repo_root / "tools" / "git-sqlite" / "git_sqlite.py"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.resolve() != script_src:
            shutil.copy2(script_src, dest)
        script_cmd_path = "tools/git-sqlite/git_sqlite.py"
    else:
        # Use relative path if script is already inside the repo, otherwise absolute
        try:
            rel = script_src.relative_to(repo_root)
            script_cmd_path = str(rel).replace("\\", "/")
        except ValueError:
            script_cmd_path = _format_cmd_path(script_src)

    py_exec = args.python or _format_cmd_path(Path(sys.executable))
    py_cmd = f'"{py_exec}" "{script_cmd_path}"'
    extensions = [ext.strip() for ext in args.extensions.split(",") if ext.strip()]

    # Configure .gitignore for SQLite transient journal files
    gitignore_lines = ["*.db-wal", "*.db-shm", "*.db-journal", "*.sqlite-wal", "*.sqlite-shm", "*.sqlite-journal"]
    if not args.no_attributes:
        _ensure_lines_in_file(
            repo_root / ".gitignore",
            "# SQLite transient journal files (git-sqlite)",
            gitignore_lines,
        )

    if args.mode == "filter":
        _run_git(["config", "filter.sqlite.clean", f"{py_cmd} clean %f"], cwd=repo_root)
        _run_git(["config", "filter.sqlite.smudge", f"{py_cmd} smudge %f"], cwd=repo_root)
        _run_git(["config", "filter.sqlite.required", "true"], cwd=repo_root)

        if not args.no_attributes:
            attr_lines = [f"*{ext} filter=sqlite diff merge -text" for ext in extensions]
            _ensure_lines_in_file(
                repo_root / ".gitattributes",
                "# SQLite databases stored as canonical SQL in Git (git-sqlite)",
                attr_lines,
            )

        # Install auto-hydrate hooks so resolved conflicts immediately become binary again
        # Guard with `[ -f ... ]` so checking out older commits before git-sqlite was added never fails
        hydrate_cmd = f'if [ -f "{script_cmd_path}" ]; then {py_cmd} hydrate --quiet; fi'
        for hook_name in ("post-commit", "post-merge", "post-checkout"):
            _install_git_hook(git_dir, hook_name, hydrate_cmd)

        # Block commits (including automatic merge commits) whose databases do not
        # load, e.g. a text-clean merge that duplicates a UNIQUE value.
        verify_cmd = (
            f'if [ -f "{script_cmd_path}" ]; then {py_cmd} verify --staged --quiet || exit 1; fi'
        )
        for hook_name in ("pre-commit", "pre-merge-commit"):
            _install_git_hook(git_dir, hook_name, verify_cmd, marker="# git-sqlite-verify")

        print(f"[git-sqlite] Installed 'filter' mode in {repo_root}")
        print("  - Git stores canonical SQL text (PR diffs, blame & auto-merges work natively)")
        print("  - Working tree keeps genuine binary SQLite .db files")
        print("  - Commits with invalid databases are blocked (pre-commit / pre-merge-commit hooks)")

    elif args.mode == "binary":
        _run_git(["config", "diff.sqlite.textconv", f"{py_cmd} textconv"], cwd=repo_root)
        _run_git(["config", "diff.sqlite.cachetextconv", "true"], cwd=repo_root)
        _run_git(["config", "merge.sqlite.name", "SQLite 3-way canonical SQL merge driver"], cwd=repo_root)
        _run_git(["config", "merge.sqlite.driver", f"{py_cmd} merge %O %A %B %P"], cwd=repo_root)

        if not args.no_attributes:
            attr_lines = [f"*{ext} diff=sqlite merge=sqlite -text" for ext in extensions]
            _ensure_lines_in_file(
                repo_root / ".gitattributes",
                "# SQLite local diff & 3-way merge drivers (git-sqlite)",
                attr_lines,
            )

        print(f"[git-sqlite] Installed 'binary' mode in {repo_root}")
        print("  - Git stores binary .db files as-is")
        print("  - Local `git diff` and `git merge` use canonical SQLite SQL")

    # Optionally hydrate any SQL-text .db files already in working tree
    tracked = _find_tracked_db_files(repo_root)
    if tracked and args.mode == "filter":
        hydrated_count = 0
        for p in tracked:
            raw = p.read_bytes()
            if raw and not is_sqlite_binary(raw) and not has_conflict_markers(raw):
                load_sql_to_db_file(raw.decode("utf-8"), p)
                _refresh_git_index_if_unchanged(repo_root, p)
                hydrated_count += 1
        if hydrated_count:
            print(f"  - Hydrated {hydrated_count} tracked database file(s) to binary SQLite")

    if args.renormalize and args.mode == "filter":
        _run_git(["add", "--renormalize", "."], cwd=repo_root)
        print("  - Renormalized tracked files in Git index (`git status` to review and commit)")

    return 0


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-sqlite",
        description="Manage SQLite .db files in Git with clean diffs, PR reviews, and 3-way merges.",
    )
    parser.add_argument(
        "--include-sequence",
        action="store_true",
        help="Include sqlite_sequence table in dumps (off by default to reduce merge conflicts).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_clean = sub.add_parser("clean", help="Git clean filter (stdin -> stdout)")
    p_clean.add_argument("file", nargs="?", default="", help="Optional file path (%f)")
    p_clean.set_defaults(func=cmd_clean)

    p_smudge = sub.add_parser("smudge", help="Git smudge filter (stdin -> stdout)")
    p_smudge.add_argument("file", nargs="?", default="", help="Optional file path (%f)")
    p_smudge.set_defaults(func=cmd_smudge)

    p_textconv = sub.add_parser("textconv", help="Git diff textconv driver")
    p_textconv.add_argument("file", help="Path to SQLite file")
    p_textconv.set_defaults(func=cmd_textconv)

    p_merge = sub.add_parser("merge", help="Git 3-way custom merge driver")
    p_merge.add_argument("base", help="Ancestor version (%O)")
    p_merge.add_argument("ours", help="Current version (%A, overwritten with result)")
    p_merge.add_argument("theirs", help="Other branch version (%B)")
    p_merge.add_argument("path", nargs="?", default="", help="Original path (%P)")
    p_merge.set_defaults(func=cmd_merge)

    p_hydrate = sub.add_parser("hydrate", help="Convert SQL-text .db files back to binary SQLite")
    p_hydrate.add_argument("files", nargs="*", help="Specific .db files (default: all tracked .db files)")
    p_hydrate.add_argument("--quiet", "-q", action="store_true", help="Suppress informational output")
    p_hydrate.set_defaults(func=cmd_hydrate)

    p_check = sub.add_parser("check", help="Verify working tree .db files are binary SQLite")
    p_check.add_argument("files", nargs="*", help="Specific .db files (default: all tracked .db files)")
    p_check.add_argument("--quiet", "-q", action="store_true", help="Suppress informational output")
    p_check.set_defaults(func=cmd_check)

    p_verify = sub.add_parser(
        "verify",
        help="Validate database blobs stored in Git (staged, or in a revision for CI)",
    )
    p_verify.add_argument("files", nargs="*", help="Specific .db files (default: all tracked/staged .db files)")
    target = p_verify.add_mutually_exclusive_group()
    target.add_argument("--staged", action="store_true", help="Check the staged versions (used by commit hooks)")
    target.add_argument("--rev", default="HEAD", help="Revision to check (default: HEAD)")
    p_verify.add_argument(
        "--no-foreign-keys", action="store_true", help="Do not report foreign key violations"
    )
    p_verify.add_argument("--quiet", "-q", action="store_true", help="Suppress informational output")
    p_verify.set_defaults(func=cmd_verify)

    p_dump = sub.add_parser("dump", help="Dump a .db file to canonical SQL")
    p_dump.add_argument("input", help="Input .db file")
    p_dump.add_argument("output", nargs="?", help="Optional output .sql file (default: stdout)")
    p_dump.set_defaults(func=cmd_dump)

    p_load = sub.add_parser("load", help="Build a binary .db file from SQL")
    p_load.add_argument("input", help="Input .sql file")
    p_load.add_argument("output", help="Output .db file")
    p_load.set_defaults(func=cmd_load)

    p_install = sub.add_parser("install", help="Configure a Git repository to use git-sqlite")
    p_install.add_argument(
        "--mode",
        choices=("filter", "binary"),
        default="filter",
        help="Integration mode: 'filter' (PR diffs + auto-merge, default) or 'binary' (local diff/merge only).",
    )
    p_install.add_argument(
        "--repo",
        default="",
        help="Path to the target Git repository (default: current directory).",
    )
    p_install.add_argument(
        "--extensions",
        default=".db,.sqlite,.sqlite3",
        help="Comma-separated file extensions to configure (default: .db,.sqlite,.sqlite3).",
    )
    p_install.add_argument(
        "--copy-into-repo",
        action="store_true",
        help="Copy git_sqlite.py into <repo>/tools/git-sqlite/git_sqlite.py for team portability.",
    )
    p_install.add_argument(
        "--python",
        default="",
        help="Python executable command to record in .git/config (default: current interpreter).",
    )
    p_install.add_argument(
        "--no-attributes",
        action="store_true",
        help="Do not modify .gitattributes or .gitignore (only configure local .git/config).",
    )
    p_install.add_argument(
        "--renormalize",
        action="store_true",
        help="Run `git add --renormalize .` after installing filter mode to convert existing tracked .db blobs.",
    )
    p_install.set_defaults(func=cmd_install)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
