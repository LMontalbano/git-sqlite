# Architecture & Internals

This document explains how `git-sqlite` turns a binary SQLite file (`.db`) into a first-class version-controlled artifact while keeping a genuine binary SQLite database in your working directory.

---

## 1. Git Pipeline in `filter` Mode (Recommended)

In `filter` mode, `.gitattributes` binds SQLite files to a Git `clean`/`smudge` filter:

```gitattributes
*.db filter=sqlite diff merge -text
```

There is still **only one file** (`app.db`) in your repository—never a duplicate `.sql` file sitting alongside it:

```mermaid
flowchart LR
    WT["Working Tree\napp.db (binary SQLite)"]
    IDX["Git Index & Object Store\napp.db (canonical LF SQL)"]
    PR["GitHub / GitLab / Bitbucket / Azure DevOps\nPR Diffs, Blame & Auto-Merge"]

    WT -- "git add / git diff\n(clean filter)" --> IDX
    IDX -- "git checkout / git pull / git merge\n(smudge filter)" --> WT
    IDX <--> PR
```

### Why `-text` alongside `diff` and `merge`?

On Windows, `core.autocrlf=true` converts `\n` to `\r\n` during checkout. Marking `*.db` with `text` would risk corrupting line endings across filter boundaries.
- `-text` prevents Git from ever rewriting CRLF/LF bytes.
- `diff` tells Git to treat the cleaned object as text for diffs.
- `merge` enables standard 3-way text merging (both locally and server-side on PRs/MRs).
- `git_sqlite.py clean` always emits UTF-8 **LF** (`\n`) bytes via `sys.stdout.buffer`.

---

## 2. Deterministic Canonical SQL Format

For Git diffs and 3-way merges to work without false conflicts, **two logically identical databases must produce byte-for-byte identical SQL**, regardless of insertion order or internal B-tree page layout.

### Deterministic Object Ordering

1. **Header & PRAGMAs**:
   - `-- git-sqlite canonical dump v1`
   - `PRAGMA foreign_keys = OFF;` (prevents foreign-key ordering issues when loading tables alphabetically)
   - `PRAGMA user_version = ...;` and `PRAGMA application_id = ...;` (preserved when non-zero—important for ORM migrations and schema versioning)
2. **Tables (alphabetical order)**:
   - Normalized `CREATE TABLE ...;` DDL
   - Rows immediately beneath their table as `INSERT INTO "table" ("col1", "col2") VALUES (...);`
   - Rows sorted by **primary key** (`PRAGMA table_xinfo` where `pk > 0`, including composite PKs and `WITHOUT ROWID` tables), or by all columns when a table has no explicit primary key.
   - Generated columns (`hidden == 2` virtual, `hidden == 3` stored) are automatically excluded from `INSERT` statements.
3. **Views** (alphabetical order)
4. **Indexes** (alphabetical order, excluding SQLite's internal `sqlite_autoindex_*`)
5. **Triggers** (alphabetical order) — **created last** so they never fire spuriously while rows are reloaded during `smudge`.
6. `PRAGMA foreign_keys = ON;`

Only SQLite's reserved `sqlite_` prefix (`sqlite_sequence`, `sqlite_stat1`, ...) is treated as internal: a user table such as `sqlitex` is dumped normally.

### Lossless Single-Line Encoding

Every `INSERT` stays on **one line** so `git diff` and `git blame` operate cleanly at the row level:
- `NULL` → `NULL`
- `INTEGER` / `REAL` → exact round-trip representation (`repr(float)`, `9e999` / `-9e999` for `±inf`)
- `BLOB` → standard SQLite hex literal `X'deadbeef'`
- `TEXT` → escaped single quotes (`''`), with `\r`, `\n`, and `\0` encoded losslessly via SQLite `char(...)` concatenation (e.g., `'Line 1' || char(10) || 'Line 2'`)

### `sqlite_sequence` (`AUTOINCREMENT`) Handling

By default, `sqlite_sequence` is omitted from dumps. When SQLite reloads explicit IDs into an `AUTOINCREMENT` table, it automatically updates `sqlite_sequence` to `MAX(id)`. Omitting it prevents spurious conflicts whenever two branches each insert a new row. Pass `--include-sequence` if you strictly need to preserve deleted high-water-mark sequence values.

---

## 3. Edge Cases Handled Automatically

| Scenario | Behavior |
| :--- | :--- |
| **Checking out a legacy binary commit** (before `git-sqlite` was adopted) | `smudge` checks the 16-byte `SQLite format 3\x00` magic header and passes existing binary blobs through untouched. Hooks guard with `[ -f ... ]` so checking out older commits before the script existed never fails. |
| **Resolving a text conflict + `git add`** | `clean` detects that stdin is SQL text (not binary), loads it into an in-memory SQLite database, and re-emits canonical SQL. Invalid SQL is reported on `stderr` and stored as-is (a failing clean filter would break `git status` for the whole repository). |
| **Invalid database in a commit or merge** | `pre-commit` and `pre-merge-commit` hooks run `verify --staged`: the staged SQL must load (`UNIQUE`, `NOT NULL`, `CHECK`), have no `PRAGMA foreign_key_check` violations, and be canonical. Run `verify` in CI to cover merges made on the Git host. |
| **Virtual tables (FTS3/4/5, R\*Tree)** | Shadow tables (`docs_data`, `rt_node`, ...) are never dumped; the virtual table's logical rows are dumped instead (`INSERT INTO docs (rowid, ...)`), so reloading rebuilds the index. External-content FTS tables are supported; contentless FTS tables (`content=''`) are rejected with an explicit error because their text cannot be read back. |
| **Re-hydrating after `git commit`** | `post-commit`, `post-merge`, and `post-checkout` hooks run `hydrate --quiet`, rebuilding the binary `.db` on disk and refreshing Git's index stat cache **only when** the cleaned OID already matches the index—keeping `git status` clean. |
| **Active WAL journal (`*.db-wal`)** | If a non-empty `-wal` file is present next to the database during `clean`, a warning is printed to `stderr` reminding you to close connections or run a checkpoint. |

---

## 4. `binary` Mode (Local-Only Alternative)

If your workflow requires raw binary `.db` files inside the remote repository (for example, external consumers downloading raw `.db` URLs directly without Git):
- `diff.sqlite.textconv` runs `git_sqlite.py textconv <file>` so `git diff` and `git log -p` show readable canonical SQL locally.
- `merge.sqlite.driver` runs `git_sqlite.py merge %O %A %B %P`:
  1. Dumps `BASE`, `OURS`, and `THEIRS` to temporary canonical SQL files.
  2. Runs `git merge-file` for a line-level 3-way merge.
  3. On clean merge, rebuilds the merged binary SQLite file into `%A`.
  4. On conflict, writes annotated SQL with standard conflict markers to `%A` and exits with `1`.

---

## 5. Performance & Platform File-Size Limits

### Fast Transactional Rebuilds

During `load` / `smudge` / `hydrate`, `_execute_sql_fast()` builds the database in a new temporary file inside a **single transaction** (`BEGIN TRANSACTION; ... COMMIT;`) with `PRAGMA synchronous = OFF`, `PRAGMA journal_mode = MEMORY`, `PRAGMA temp_store = MEMORY`, and a 64 MB page cache, then switches back to `PRAGMA journal_mode = DELETE` and `PRAGMA synchronous = FULL` before atomically replacing the target file via `os.replace`.

### Measured Benchmarks (Windows, Python 3.11)

| Dataset | `dump` (`.db` → SQL) | `load` (SQL → `.db`) | `.db` / SQL Size |
| :--- | :--- | :--- | :--- |
| **5,000 rows** (4 cols) | `0.010 s` | `0.014 s` | 0.3 MB / 0.6 MB |
| **50,000 rows** (4 cols) | `0.098 s` | `0.122 s` | 2.9 MB / 6.1 MB |
| **100,000 rows** (4 cols) | `0.185 s` | `0.242 s` | 5.7 MB / 12.1 MB |
| **450,000 rows** (3 tables + 3 indexes) | `1.11 s` | `2.20 s` | 90.7 MB / 129.0 MB |

On the **90.7 MB / 450,000-row** database with real Git commands in `filter` mode:
- `git status` (when `.db` is unchanged): **39 ms** (Git's stat cache skips `clean`)
- `git diff` (1 row modified out of 450,000): **4.3 s** (13-line diff)
- `git add` + `git commit` (1 row modified): **3.2 s**
- `git checkout` between branches where `.db` changed: **3.8 s**
- Total `.git/` size after 2 commits (packed): **6.5 MB** (SQL text compresses > 90%!)

### Git Hosting Per-File Limits to Keep in Mind

Canonical SQL is roughly **1.2×–1.4×** the size of the binary `.db` file. Keep your Git host's single-file push limit in mind for very large databases:

| Host | Max Individual File Size on `git push` | Notes |
| :--- | :--- | :--- |
| **GitHub** | **100 MB** *(warning at 50 MB)* | Practical ceiling ~65–70 MB binary `.db` |
| **Bitbucket Cloud** | **100 MB** | 4 GB hard repo size cap |
| **Bitbucket Data Center** | **Configurable** | No fixed 100 MB cap by default |
| **GitLab.com (Free)** | **100 MiB** | 10 GiB repo cap |
| **GitLab.com (Premium / Ultimate)** | **No fixed 100 MB per-file cap** | 5 GiB max push size (unless Push Rules set) |
| **GitLab Self-Managed** | **Configurable** | Controlled by instance settings & reverse proxy |
