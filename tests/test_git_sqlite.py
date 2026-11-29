#!/usr/bin/env python3
"""
Unit and end-to-end Git integration tests for git-sqlite.
Run with: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

import git_sqlite  # noqa: E402


def _has_fts_and_rtree() -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE a USING fts5(x)")
        conn.execute("CREATE VIRTUAL TABLE b USING fts4(x)")
        conn.execute("CREATE VIRTUAL TABLE c USING rtree(id, x0, x1)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


HAS_FTS_AND_RTREE = _has_fts_and_rtree()


def run_cmd(
    args: list[str],
    cwd: Path,
    check: bool = True,
) -> subprocess.CompletedProcess:
    res = subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and res.returncode != 0:
        raise AssertionError(
            f"Command failed ({res.returncode}): {args}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def init_git_repo(repo_dir: Path, autocrlf: str = "true") -> None:
    run_cmd(["git", "init", "-b", "main"], cwd=repo_dir)
    run_cmd(["git", "config", "user.name", "Test Dev"], cwd=repo_dir)
    run_cmd(["git", "config", "user.email", "dev@example.com"], cwd=repo_dir)
    run_cmd(["git", "config", "core.autocrlf", autocrlf], cwd=repo_dir)


def create_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            PRAGMA user_version = 7;
            PRAGMA application_id = 12345;

            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT UNIQUE
            );

            CREATE TABLE products (
                sku TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                price REAL NOT NULL
            );

            INSERT INTO users (id, name, email) VALUES (1, 'Alice', 'alice@example.com');
            INSERT INTO users (id, name, email) VALUES (2, 'Bob', 'bob@example.com');
            INSERT INTO users (id, name, email) VALUES (3, 'Charlie', 'charlie@example.com');

            INSERT INTO products (sku, title, price) VALUES ('SKU-1', 'Clavier', 89.99);
            INSERT INTO products (sku, title, price) VALUES ('SKU-2', 'Souris', 49.5);
            """
        )
        conn.commit()
    finally:
        conn.close()


class TestCanonicalDumpLoad(unittest.TestCase):
    def test_roundtrip_all_types_and_schema_objects(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db1 = tmp / "orig.db"
            db2 = tmp / "rebuilt.db"

            conn = sqlite3.connect(str(db1))
            try:
                conn.executescript(
                    """
                    PRAGMA user_version = 42;
                    PRAGMA application_id = 987654;
                    PRAGMA foreign_keys = ON;

                    -- Alphabetically BEFORE zzz_parents to verify FK load order safety
                    CREATE TABLE zzz_parents (
                        id INTEGER PRIMARY KEY,
                        label TEXT NOT NULL
                    );

                    CREATE TABLE aaa_children (
                        id INTEGER PRIMARY KEY,
                        parent_id INTEGER NOT NULL REFERENCES zzz_parents(id),
                        payload BLOB,
                        note TEXT,
                        score REAL,
                        computed_len INTEGER GENERATED ALWAYS AS (length(note)) STORED
                    );

                    CREATE TABLE composite_pk (
                        tenant TEXT NOT NULL,
                        code INTEGER NOT NULL,
                        val TEXT,
                        PRIMARY KEY (tenant, code)
                    ) WITHOUT ROWID;

                    CREATE TABLE no_pk (
                        a TEXT,
                        b INTEGER
                    );

                    CREATE TABLE audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        msg TEXT
                    );

                    CREATE TRIGGER trg_after_parent_insert
                    AFTER INSERT ON zzz_parents
                    BEGIN
                        INSERT INTO audit_log (msg) VALUES ('inserted:' || NEW.label);
                    END;

                    CREATE INDEX idx_children_parent ON aaa_children(parent_id);
                    CREATE VIEW v_parent_count AS SELECT count(*) AS cnt FROM zzz_parents;
                    """
                )
                conn.execute("INSERT INTO zzz_parents (id, label) VALUES (10, 'Root')")
                # Clear audit_log to make sure trigger does NOT re-fire during load_db!
                conn.execute("DELETE FROM audit_log")
                conn.execute(
                    "INSERT INTO aaa_children (id, parent_id, payload, note, score) VALUES (?, ?, ?, ?, ?)",
                    (
                        1,
                        10,
                        b"\x00\x0a\x0d\xffbinary\xde\xad\xbe\xef",
                        "Ligne 1\nLigne 2\r\nC'est l'été 🚀\x00fin",
                        3.141592653589793,
                    ),
                )
                conn.execute(
                    "INSERT INTO aaa_children (id, parent_id, payload, note, score) VALUES (?, ?, ?, ?, ?)",
                    (2, 10, None, "", float("inf")),
                )
                conn.execute("INSERT INTO composite_pk (tenant, code, val) VALUES ('b', 2, 'v2')")
                conn.execute("INSERT INTO composite_pk (tenant, code, val) VALUES ('a', 1, 'v1')")
                conn.execute("INSERT INTO no_pk (a, b) VALUES ('z', 2), ('a', 1)")
                conn.commit()
            finally:
                conn.close()

            sql1 = git_sqlite.dump_db_file(db1)
            # Every INSERT statement must be single-line
            for line in sql1.splitlines():
                if line.startswith("INSERT INTO "):
                    self.assertTrue(line.endswith(";"), f"Expected single-line INSERT: {line}")

            git_sqlite.load_sql_to_db_file(sql1, db2)
            sql2 = git_sqlite.dump_db_file(db2)
            self.assertEqual(sql1, sql2)

            # Verify exact values & metadata in rebuilt DB
            conn2 = sqlite3.connect(str(db2))
            try:
                self.assertEqual(conn2.execute("PRAGMA user_version").fetchone()[0], 42)
                self.assertEqual(conn2.execute("PRAGMA application_id").fetchone()[0], 987654)
                # Trigger must NOT have fired during load!
                self.assertEqual(conn2.execute("SELECT count(*) FROM audit_log").fetchone()[0], 0)
                # Trigger MUST still work on new inserts!
                conn2.execute("INSERT INTO zzz_parents (id, label) VALUES (11, 'New')")
                self.assertEqual(
                    conn2.execute("SELECT msg FROM audit_log").fetchall(),
                    [("inserted:New",)],
                )
                # Verify binary, multiline text, NUL byte, unicode, generated column
                row1 = conn2.execute(
                    "SELECT payload, note, score, computed_len FROM aaa_children WHERE id = 1"
                ).fetchone()
                self.assertEqual(row1[0], b"\x00\x0a\x0d\xffbinary\xde\xad\xbe\xef")
                self.assertEqual(row1[1], "Ligne 1\nLigne 2\r\nC'est l'été 🚀\x00fin")
                self.assertEqual(row1[2], 3.141592653589793)
                # SQLite length() stops at embedded NUL byte; compare with SQLite's own length()
                expected_sql_len = conn2.execute(
                    "SELECT length(note) FROM aaa_children WHERE id = 1"
                ).fetchone()[0]
                self.assertEqual(row1[3], expected_sql_len)
                # Verify view & index exist
                self.assertEqual(conn2.execute("SELECT cnt FROM v_parent_count").fetchone()[0], 2)
            finally:
                conn2.close()

    def test_determinism_regardless_of_insertion_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_a = tmp / "a.db"
            db_b = tmp / "b.db"

            for path, order in ((db_a, [(1, "A"), (2, "B"), (3, "C")]), (db_b, [(3, "C"), (1, "A"), (2, "B")])):
                conn = sqlite3.connect(str(path))
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
                conn.executemany("INSERT INTO items VALUES (?, ?)", order)
                conn.commit()
                conn.close()

            self.assertEqual(git_sqlite.dump_db_file(db_a), git_sqlite.dump_db_file(db_b))

    def test_load_external_sql_with_explicit_transaction_and_journal_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ext.db"
            external_sql = (
                "BEGIN TRANSACTION;\n"
                "CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT);\n"
                "INSERT INTO t VALUES (1, 'ok');\n"
                "COMMIT;\n"
            )
            git_sqlite.load_sql_to_db_file(external_sql, db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(conn.execute("SELECT v FROM t WHERE id = 1").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            finally:
                conn.close()

    def test_large_table_roundtrip_10k_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db1 = tmp / "large.db"
            db2 = tmp / "large_rebuilt.db"

            conn = sqlite3.connect(str(db1))
            conn.execute("CREATE TABLE params (id INTEGER PRIMARY KEY, code TEXT, label TEXT, val REAL)")
            conn.executemany(
                "INSERT INTO params VALUES (?, ?, ?, ?)",
                [(i, f"P_{i:06d}", f"Parametre {i}", i * 0.5) for i in range(1, 10001)],
            )
            conn.commit()
            conn.close()

            sql = git_sqlite.dump_db_file(db1)
            git_sqlite.load_sql_to_db_file(sql, db2)
            self.assertEqual(sql, git_sqlite.dump_db_file(db2))

            conn2 = sqlite3.connect(str(db2))
            try:
                self.assertEqual(conn2.execute("SELECT count(*) FROM params").fetchone()[0], 10000)
                self.assertEqual(conn2.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            finally:
                conn2.close()

    def test_tables_and_indexes_whose_name_starts_with_sqlite_are_kept(self) -> None:
        # Only the reserved "sqlite_" prefix is internal; "sqlitex" is a user table.
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE sqlitex (id INTEGER PRIMARY KEY, v TEXT);
            CREATE TABLE sqlite3_cache (k TEXT PRIMARY KEY, v TEXT);
            CREATE INDEX sqlitex_idx ON sqlitex(v);
            INSERT INTO sqlitex VALUES (1, 'keep me');
            INSERT INTO sqlite3_cache VALUES ('a', 'b');
            ANALYZE;
            """
        )
        sql = git_sqlite._dump_connection(conn)
        conn.close()

        self.assertIn("'keep me'", sql)
        self.assertIn('INSERT INTO "sqlite3_cache"', sql)
        self.assertIn("CREATE INDEX sqlitex_idx", sql)
        self.assertNotIn("sqlite_stat1", sql)
        self.assertEqual(git_sqlite.canonicalize_sql(sql), sql)

    def _assert_virtual_tables_roundtrip(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE VIRTUAL TABLE docs USING fts5(title, body);
            INSERT INTO docs (rowid, title, body) VALUES (7, 'a', 'hello world');
            INSERT INTO docs (rowid, title, body) VALUES (3, 'b', 'multi' || char(10) || 'line');
            CREATE TABLE src (id INTEGER PRIMARY KEY, body TEXT);
            INSERT INTO src VALUES (1, 'external one'), (2, 'external two');
            CREATE VIRTUAL TABLE src_fts USING fts5(body, content='src', content_rowid='id');
            INSERT INTO src_fts (src_fts) VALUES ('rebuild');
            CREATE VIRTUAL TABLE notes USING fts4(body);
            INSERT INTO notes (docid, body) VALUES (5, 'four');
            CREATE VIRTUAL TABLE boxes USING rtree(id, minx, maxx);
            INSERT INTO boxes VALUES (9, 1.5, 2.5);
            """
        )
        sql = git_sqlite._dump_connection(conn)
        conn.close()

        # Shadow tables are rebuilt by their virtual table, never dumped
        for shadow in ("docs_data", "docs_config", "notes_segments", "boxes_node"):
            self.assertNotIn(f"TABLE: {shadow}", sql)
        self.assertEqual(git_sqlite.canonicalize_sql(sql), sql)

        rebuilt = sqlite3.connect(":memory:")
        try:
            git_sqlite._execute_sql_fast(rebuilt, sql, is_memory=True)
            self.assertEqual(rebuilt.execute("SELECT rowid FROM docs WHERE docs MATCH 'hello'").fetchall(), [(7,)])
            self.assertEqual(rebuilt.execute("SELECT rowid FROM docs WHERE docs MATCH 'line'").fetchall(), [(3,)])
            self.assertEqual(rebuilt.execute("SELECT rowid FROM src_fts WHERE src_fts MATCH 'two'").fetchall(), [(2,)])
            self.assertEqual(rebuilt.execute("SELECT docid FROM notes WHERE notes MATCH 'four'").fetchall(), [(5,)])
            self.assertEqual(rebuilt.execute("SELECT id FROM boxes WHERE minx < 2").fetchall(), [(9,)])
        finally:
            rebuilt.close()

    @unittest.skipUnless(HAS_FTS_AND_RTREE, "SQLite build lacks FTS4/FTS5/R*Tree")
    def test_virtual_tables_fts_and_rtree_roundtrip(self) -> None:
        self._assert_virtual_tables_roundtrip()

    @unittest.skipUnless(HAS_FTS_AND_RTREE, "SQLite build lacks FTS4/FTS5/R*Tree")
    def test_virtual_tables_roundtrip_on_sqlite_without_table_list_pragma(self) -> None:
        with mock.patch.object(git_sqlite.sqlite3, "sqlite_version_info", (3, 30, 0)):
            self._assert_virtual_tables_roundtrip()

    @unittest.skipUnless(HAS_FTS_AND_RTREE, "SQLite build lacks FTS4/FTS5/R*Tree")
    def test_contentless_fts_is_rejected_with_a_clear_error(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE idx USING fts5(body, content='')")
        with self.assertRaisesRegex(ValueError, "Contentless"):
            git_sqlite._dump_connection(conn)
        conn.close()


class TestVerifyBlob(unittest.TestCase):
    BASE = (
        "CREATE TABLE parents (id INTEGER PRIMARY KEY);\n"
        "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT UNIQUE, "
        "parent_id INTEGER REFERENCES parents(id));\n"
        "INSERT INTO parents VALUES (1);\n"
    )

    def _canonical(self, extra: str) -> bytes:
        return git_sqlite.canonicalize_sql(self.BASE + extra).encode("utf-8")

    def test_valid_canonical_blob_has_no_problem(self) -> None:
        blob = self._canonical("INSERT INTO users VALUES (1, 'a@x', 1);\n")
        self.assertEqual(git_sqlite.verify_sql_blob(blob), [])

    def test_unique_violation_is_reported(self) -> None:
        blob = self._canonical("INSERT INTO users VALUES (1, 'a@x', 1);\n").replace(
            b"PRAGMA foreign_keys = ON;", b'INSERT INTO "users" VALUES (2, \'a@x\', 1);\nPRAGMA foreign_keys = ON;'
        )
        problems = git_sqlite.verify_sql_blob(blob)
        self.assertEqual(len(problems), 1)
        self.assertIn("UNIQUE", problems[0])

    def test_foreign_key_violation_is_reported_unless_disabled(self) -> None:
        blob = self._canonical("INSERT INTO users VALUES (1, 'a@x', 99);\n")
        problems = git_sqlite.verify_sql_blob(blob)
        self.assertEqual(len(problems), 1)
        self.assertIn("foreign key", problems[0])
        self.assertEqual(git_sqlite.verify_sql_blob(blob, check_foreign_keys=False), [])

    def test_conflict_markers_binary_and_non_canonical_are_reported(self) -> None:
        self.assertIn("conflict", git_sqlite.verify_sql_blob(b"<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> b\n")[0])
        self.assertIn("binary", git_sqlite.verify_sql_blob(git_sqlite.SQLITE_MAGIC + b"\x00" * 100)[0])
        self.assertIn("canonical", git_sqlite.verify_sql_blob(self.BASE.encode("utf-8"))[0])


class TestGitFilterModeEndToEnd(unittest.TestCase):
    def _setup_repo(self, repo: Path) -> None:
        init_git_repo(repo, autocrlf="true")
        res = run_cmd(
            [
                sys.executable,
                str(ROOT_DIR / "git_sqlite.py"),
                "install",
                "--mode",
                "filter",
                "--repo",
                str(repo),
                "--copy-into-repo",
            ],
            cwd=repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_diff_blame_and_auto_merge_like_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            self._setup_repo(repo)

            db_path = repo / "app.db"
            create_sample_db(db_path)

            run_cmd(["git", "add", "."], cwd=repo)
            run_cmd(["git", "commit", "-m", "Initial commit with app.db"], cwd=repo)

            # 1. Stored object in Git MUST be canonical SQL text (PR-friendly!)
            blob = run_cmd(["git", "show", "HEAD:app.db"], cwd=repo).stdout
            self.assertIn("-- git-sqlite canonical dump v1", blob)
            self.assertIn("INSERT INTO \"users\"", blob)

            # 2. File on disk MUST remain a real binary SQLite database
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))

            # 3. `git diff` after editing a row shows human-readable line diff
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE users SET name = 'Alicia' WHERE id = 1")
            conn.commit()
            conn.close()

            diff_out = run_cmd(["git", "diff", "app.db"], cwd=repo).stdout
            self.assertIn("-INSERT INTO \"users\" (\"id\", \"name\", \"email\") VALUES (1, 'Alice', 'alice@example.com');", diff_out)
            self.assertIn("+INSERT INTO \"users\" (\"id\", \"name\", \"email\") VALUES (1, 'Alicia', 'alice@example.com');", diff_out)

            # Reset modification before branch merge test
            run_cmd(["git", "checkout", "--", "app.db"], cwd=repo)
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))

            # 4. `git blame` works line-by-line on app.db!
            blame_out = run_cmd(["git", "blame", "app.db"], cwd=repo).stdout
            self.assertIn("Test Dev", blame_out)
            self.assertIn("Alice", blame_out)

            # 5. Auto-merge across two branches touching different tables/rows!
            run_cmd(["git", "checkout", "-b", "feature/users"], cwd=repo)
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO users (id, name, email) VALUES (4, 'Diane', 'diane@example.com')")
            conn.commit()
            conn.close()
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Add Diane"], cwd=repo)

            run_cmd(["git", "checkout", "main"], cwd=repo)
            run_cmd(["git", "checkout", "-b", "feature/products"], cwd=repo)
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO products (sku, title, price) VALUES ('SKU-3', 'Ecran', 299.0)")
            conn.commit()
            conn.close()
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Add Ecran"], cwd=repo)

            # Merge feature/users into feature/products -> MUST auto-merge cleanly!
            merge_res = run_cmd(["git", "merge", "--no-edit", "feature/users"], cwd=repo)
            self.assertEqual(merge_res.returncode, 0, merge_res.stderr)

            # Working tree app.db MUST be valid binary SQLite containing BOTH changes!
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))
            conn = sqlite3.connect(str(db_path))
            users = conn.execute("SELECT name FROM users ORDER BY id").fetchall()
            products = conn.execute("SELECT title FROM products ORDER BY sku").fetchall()
            conn.close()
            self.assertEqual([u[0] for u in users], ["Alice", "Bob", "Charlie", "Diane"])
            self.assertEqual([p[0] for p in products], ["Clavier", "Souris", "Ecran"])

            status = run_cmd(["git", "status", "--porcelain"], cwd=repo).stdout.strip()
            self.assertEqual(status, "")

    def test_real_conflict_resolution_and_auto_hydrate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            self._setup_repo(repo)

            db_path = repo / "app.db"
            create_sample_db(db_path)
            run_cmd(["git", "add", "."], cwd=repo)
            run_cmd(["git", "commit", "-m", "Base DB"], cwd=repo)

            # Branch A edits user 1 -> Alice-A
            run_cmd(["git", "checkout", "-b", "branch-a"], cwd=repo)
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE users SET name = 'Alice-A' WHERE id = 1")
            conn.commit()
            conn.close()
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Edit user 1 -> Alice-A"], cwd=repo)

            # Branch B edits user 1 -> Alice-B
            run_cmd(["git", "checkout", "main"], cwd=repo)
            run_cmd(["git", "checkout", "-b", "branch-b"], cwd=repo)
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE users SET name = 'Alice-B' WHERE id = 1")
            conn.commit()
            conn.close()
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Edit user 1 -> Alice-B"], cwd=repo)

            # Merge branch-a into branch-b -> MUST report a text conflict
            merge_res = run_cmd(["git", "merge", "branch-a"], cwd=repo, check=False)
            self.assertNotEqual(merge_res.returncode, 0)

            conflicted_text = db_path.read_text(encoding="utf-8")
            self.assertIn("<<<<<<<", conflicted_text)
            self.assertIn("Alice-B", conflicted_text)
            self.assertIn("Alice-A", conflicted_text)

            # Resolve conflict in text editor (choosing 'Alice-AB')
            resolved_lines = []
            in_conflict = False
            for line in conflicted_text.splitlines():
                if line.startswith("<<<<<<<"):
                    in_conflict = True
                    resolved_lines.append(
                        'INSERT INTO "users" ("id", "name", "email") VALUES (1, \'Alice-AB\', \'alice@example.com\');'
                    )
                elif line.startswith(">>>>>>>"):
                    in_conflict = False
                elif not in_conflict:
                    resolved_lines.append(line)
            db_path.write_text("\n".join(resolved_lines) + "\n", encoding="utf-8", newline="\n")

            # Stage and commit resolved SQL
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "--no-edit"], cwd=repo)

            # post-commit hook MUST have automatically hydrated app.db back to binary SQLite!
            self.assertTrue(
                git_sqlite.is_sqlite_binary(db_path.read_bytes()),
                "app.db should be automatically hydrated back to binary SQLite after commit",
            )
            conn = sqlite3.connect(str(db_path))
            name = conn.execute("SELECT name FROM users WHERE id = 1").fetchone()[0]
            conn.close()
            self.assertEqual(name, "Alice-AB")

            # Working tree must remain completely clean after hydration
            status = run_cmd(["git", "status", "--porcelain"], cwd=repo).stdout.strip()
            self.assertEqual(status, "")

    def test_text_clean_merge_producing_invalid_db_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            self._setup_repo(repo)
            script = repo / "tools" / "git-sqlite" / "git_sqlite.py"

            db_path = repo / "app.db"
            create_sample_db(db_path)
            run_cmd(["git", "add", "."], cwd=repo)
            run_cmd(["git", "commit", "-m", "Base DB"], cwd=repo)

            def set_email(user_id: int, email: str) -> None:
                conn = sqlite3.connect(str(db_path))
                conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, user_id))
                conn.commit()
                conn.close()

            # Each branch edits a different (non-adjacent) row -> clean text merge,
            # but both set the same UNIQUE email -> the merged database cannot exist.
            run_cmd(["git", "checkout", "-b", "branch-a"], cwd=repo)
            set_email(1, "dup@example.com")
            run_cmd(["git", "commit", "-am", "a"], cwd=repo)
            run_cmd(["git", "checkout", "main"], cwd=repo)
            run_cmd(["git", "checkout", "-b", "branch-b"], cwd=repo)
            set_email(3, "dup@example.com")
            run_cmd(["git", "commit", "-am", "b"], cwd=repo)
            head_before = run_cmd(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

            # pre-merge-commit hook MUST refuse to record the merge commit
            merge_res = run_cmd(["git", "merge", "--no-edit", "branch-a"], cwd=repo, check=False)
            self.assertNotEqual(merge_res.returncode, 0)
            self.assertIn("UNIQUE", merge_res.stderr)
            self.assertEqual(run_cmd(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip(), head_before)

            # The repository MUST stay usable (the clean filter no longer fails)
            self.assertEqual(run_cmd(["git", "status", "--porcelain"], cwd=repo, check=False).returncode, 0)
            self.assertEqual(run_cmd(["git", "diff", "HEAD"], cwd=repo, check=False).returncode, 0)

            # A plain `git commit` of the broken result is refused too (pre-commit hook)
            commit_res = run_cmd(["git", "commit", "--no-edit"], cwd=repo, check=False)
            self.assertNotEqual(commit_res.returncode, 0)

            # Fix the SQL like any source file, then commit -> merge recorded & hydrated
            text = db_path.read_text(encoding="utf-8")
            fixed = text.replace(
                "VALUES (3, 'Charlie', 'dup@example.com')", "VALUES (3, 'Charlie', 'charlie@example.com')"
            )
            self.assertNotEqual(text, fixed)
            db_path.write_text(fixed, encoding="utf-8", newline="\n")
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "--no-edit"], cwd=repo)
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))
            self.assertEqual(run_cmd(["git", "status", "--porcelain"], cwd=repo).stdout.strip(), "")
            self.assertEqual(run_cmd([sys.executable, str(script), "verify"], cwd=repo).returncode, 0)

            # CI safety net: a merge recorded without hooks (--no-verify, or on the
            # Git host) is caught by `verify` on the resulting revision
            run_cmd(["git", "checkout", "-b", "branch-c", head_before], cwd=repo)
            run_cmd(["git", "merge", "--no-verify", "--no-edit", "branch-a"], cwd=repo, check=False)
            verify_res = run_cmd([sys.executable, str(script), "verify"], cwd=repo, check=False)
            self.assertNotEqual(verify_res.returncode, 0)
            self.assertIn("UNIQUE", verify_res.stderr)

    def test_existing_repo_migration_and_legacy_commit_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            init_git_repo(repo, autocrlf="true")

            # Commit a legacy binary .db BEFORE git-sqlite is installed
            db_path = repo / "legacy.db"
            create_sample_db(db_path)
            run_cmd(["git", "add", "legacy.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Legacy binary DB"], cwd=repo)
            legacy_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

            # Install git-sqlite with --renormalize
            run_cmd(
                [
                    sys.executable,
                    str(ROOT_DIR / "git_sqlite.py"),
                    "install",
                    "--mode",
                    "filter",
                    "--repo",
                    str(repo),
                    "--copy-into-repo",
                    "--renormalize",
                ],
                cwd=repo,
            )
            run_cmd(["git", "add", "."], cwd=repo)
            run_cmd(["git", "commit", "-m", "Adopt git-sqlite"], cwd=repo)

            # Now HEAD:legacy.db is canonical SQL text
            blob = run_cmd(["git", "show", "HEAD:legacy.db"], cwd=repo).stdout
            self.assertIn("-- git-sqlite canonical dump v1", blob)
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))

            # Checking out the legacy binary commit must still produce a valid binary DB!
            run_cmd(["git", "checkout", legacy_sha], cwd=repo)
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))
            conn = sqlite3.connect(str(db_path))
            self.assertEqual(conn.execute("SELECT count(*) FROM users").fetchone()[0], 3)
            conn.close()

    def test_fresh_clone_check_and_install_onboarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            origin = base / "origin"
            clone = base / "clone"
            origin.mkdir()
            self._setup_repo(origin)

            create_sample_db(origin / "app.db")
            run_cmd(["git", "add", "."], cwd=origin)
            run_cmd(["git", "commit", "-m", "Initial DB"], cwd=origin)

            # Teammate clones without global filters installed
            run_cmd(["git", "clone", str(origin), str(clone)], cwd=base)
            cloned_db = clone / "app.db"

            # Before setup, file on disk is SQL text, so `check` catches it (exit 1)
            self.assertFalse(git_sqlite.is_sqlite_binary(cloned_db.read_bytes()))
            check_before = run_cmd(
                [sys.executable, str(clone / "tools" / "git-sqlite" / "git_sqlite.py"), "check"],
                cwd=clone,
                check=False,
            )
            self.assertNotEqual(check_before.returncode, 0)

            # Teammate runs the 1-line install from inside the cloned repo
            run_cmd(
                [sys.executable, str(clone / "tools" / "git-sqlite" / "git_sqlite.py"), "install", "--mode", "filter"],
                cwd=clone,
            )

            # Now app.db is a real binary SQLite DB, `check` succeeds, and `git status` is clean!
            self.assertTrue(git_sqlite.is_sqlite_binary(cloned_db.read_bytes()))
            check_after = run_cmd(
                [sys.executable, str(clone / "tools" / "git-sqlite" / "git_sqlite.py"), "check"],
                cwd=clone,
            )
            self.assertEqual(check_after.returncode, 0)
            status = run_cmd(["git", "status", "--porcelain"], cwd=clone).stdout.strip()
            self.assertEqual(status, "")


class TestGitBinaryModeEndToEnd(unittest.TestCase):
    def test_binary_mode_textconv_diff_and_3way_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            init_git_repo(repo, autocrlf="true")

            run_cmd(
                [
                    sys.executable,
                    str(ROOT_DIR / "git_sqlite.py"),
                    "install",
                    "--mode",
                    "binary",
                    "--repo",
                    str(repo),
                    "--copy-into-repo",
                ],
                cwd=repo,
            )

            db_path = repo / "app.db"
            create_sample_db(db_path)
            run_cmd(["git", "add", "."], cwd=repo)
            run_cmd(["git", "commit", "-m", "Base binary DB"], cwd=repo)

            # In binary mode, Git stores raw SQLite binary blob
            raw_blob = subprocess.run(
                ["git", "show", "HEAD:app.db"],
                cwd=str(repo),
                capture_output=True,
                check=True,
            ).stdout
            self.assertTrue(git_sqlite.is_sqlite_binary(raw_blob))

            # Branch 1 modifies users
            run_cmd(["git", "checkout", "-b", "b1"], cwd=repo)
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO users VALUES (4, 'Eve', 'eve@example.com')")
            conn.commit()
            conn.close()

            # `git diff` uses textconv -> readable SQL diff!
            diff_out = run_cmd(["git", "diff", "app.db"], cwd=repo).stdout
            self.assertIn("+INSERT INTO \"users\" (\"id\", \"name\", \"email\") VALUES (4, 'Eve', 'eve@example.com');", diff_out)

            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Add Eve"], cwd=repo)

            # Branch 2 modifies products
            run_cmd(["git", "checkout", "main"], cwd=repo)
            run_cmd(["git", "checkout", "-b", "b2"], cwd=repo)
            conn = sqlite3.connect(str(db_path))
            conn.execute("INSERT INTO products VALUES ('SKU-3', 'Casque', 120.0)")
            conn.commit()
            conn.close()
            run_cmd(["git", "add", "app.db"], cwd=repo)
            run_cmd(["git", "commit", "-m", "Add Casque"], cwd=repo)

            # 3-way merge driver merges binary DBs cleanly!
            merge_res = run_cmd(["git", "merge", "--no-edit", "b1"], cwd=repo)
            self.assertEqual(merge_res.returncode, 0, merge_res.stderr)
            self.assertTrue(git_sqlite.is_sqlite_binary(db_path.read_bytes()))

            conn = sqlite3.connect(str(db_path))
            users = [r[0] for r in conn.execute("SELECT name FROM users ORDER BY id").fetchall()]
            products = [r[0] for r in conn.execute("SELECT title FROM products ORDER BY sku").fetchall()]
            conn.close()
            self.assertEqual(users, ["Alice", "Bob", "Charlie", "Eve"])
            self.assertEqual(products, ["Clavier", "Souris", "Casque"])


if __name__ == "__main__":
    unittest.main()
