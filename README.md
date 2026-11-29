# git-sqlite

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](#)
[![SQLite 3](https://img.shields.io/badge/SQLite-3-003B57.svg)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Manage SQLite database files (`.db`, `.sqlite`, `.sqlite3`) in Git **like ordinary source code**—for any language or stack (.NET, Java, Python, Node.js, Go, C++, Rust, etc.):

- **Line-by-line diffs** in `git diff`, your IDE, and **Pull Requests / Merge Requests** (GitHub, GitLab, Bitbucket, Azure DevOps)
- **`git blame`**, `git log -p`, `git cherry-pick`, and `git rebase` at the row and schema level
- **Automatic conflict-free merges** when two branches edit different tables or rows
- **Standard conflict resolution** (`<<<<<<<`, `=======`, `>>>>>>>`) in any editor or 3-way merge tool when two branches edit the exact same row—with **automatic database validation before every commit and merge commit** and **automatic binary `.db` rebuild on `git commit`**
- **Fast on large databases**: single-transaction rebuilds (~0.24 s for 100,000 rows; ~2.2 s for 450,000 rows / ~91 MB) and ~0 ms `git status` when unchanged
- **Zero external dependencies**: single-file Python 3 standard library script (`sqlite3` built-in)—works on Windows, Linux, macOS, and CI without installing `sqlite3.exe`

```mermaid
flowchart LR
    WT["Local Working Tree\napp.db (genuine binary SQLite)"]
    GIT["Git History & Pull Requests\napp.db (deterministic canonical SQL)"]

    WT -- "git add / git diff\n(clean filter)" --> GIT
    GIT -- "git checkout / git pull / git merge\n(smudge filter)" --> WT
```

There is still **only one `app.db` file** in your repository—never a duplicate `.sql` file sitting next to it. Just like Git LFS, Git transparently converts between binary SQLite on disk and canonical SQL inside Git using native `clean`/`smudge` filters.

---

## Two Modes Available

| Feature | `filter` Mode (**Recommended**) | `binary` Mode (Alternative) |
| :--- | :--- | :--- |
| Content stored in Git | Deterministic canonical SQL (UTF-8 LF) | Raw binary `.db` blob |
| File on your local disk | **Genuine binary SQLite `.db`** | **Genuine binary SQLite `.db`** |
| Readable diffs in PRs/MRs (GitHub / GitLab / Bitbucket / Azure DevOps) | **Yes, natively line-by-line** | No ("Binary file") |
| Server-side PR auto-merge | **Yes, natively** | No (binary conflict on server) |
| Local `git diff` & 3-way `git merge` | **Yes** | **Yes** (`textconv` + custom 3-way merge driver) |
| `git blame` & inline PR review comments | **Yes** | No |
| One-time setup after `git clone` | 1 command (or automated in your build) | Optional (local diff/merge only) |

---

## Quick Start (Existing Repository)

### Option 1: One-Command Setup (Recommended)

Clone or download this repository, then run the setup script against your target repository:

**Windows (PowerShell):**
```powershell
# Copies git_sqlite.py into <your-repo>/tools/git-sqlite/, configures Git,
# updates .gitattributes/.gitignore, and converts existing tracked .db files:
.\setup.ps1 -RepoPath "C:\Path\To\YourRepo" -CopyIntoRepo -Renormalize
```

**Linux / macOS / Git Bash:**
```sh
./setup.sh --repo /path/to/your-repo --copy-into-repo --renormalize
```

Then commit the setup in your repository:
```bash
cd /path/to/your-repo
git status
git add .
git commit -m "Configure git-sqlite for SQLite diffs and merges"
```

### Option 2: Manual Setup (Copy-Paste)

1. Copy [`git_sqlite.py`](git_sqlite.py) into `tools/git-sqlite/git_sqlite.py` in your repository.
2. Add the following to `.gitattributes` (see [`templates/gitattributes-filter`](templates/gitattributes-filter))—or target a single database file such as `data/app.db`:
   ```gitattributes
   *.db filter=sqlite diff merge -text
   *.sqlite filter=sqlite diff merge -text
   *.sqlite3 filter=sqlite diff merge -text
   ```
   > **Windows note**: `-text` prevents `core.autocrlf=true` from mangling line endings across filter boundaries, while `diff` and `merge` remain enabled on the canonical LF SQL.
3. Ignore transient SQLite journal files in `.gitignore`:
   ```gitignore
   *.db-wal
   *.db-shm
   *.db-journal
   ```
4. Configure local Git filters (once per clone):
   ```bash
   python tools/git-sqlite/git_sqlite.py install --mode filter --renormalize
   ```
   *(For local-only binary mode, use `--mode binary` and [`templates/gitattributes-binary`](templates/gitattributes-binary).)*

---

## Example Diff in Git / Pull Requests

```diff
 -- TABLE: users
 -- ============================================================================
 CREATE TABLE users (
     id INTEGER PRIMARY KEY,
     name TEXT NOT NULL,
     email TEXT UNIQUE
 );
 
-INSERT INTO "users" ("id", "name", "email") VALUES (1, 'Alice', 'alice@example.com');
+INSERT INTO "users" ("id", "name", "email") VALUES (1, 'Alicia', 'alice@example.com');
 INSERT INTO "users" ("id", "name", "email") VALUES (2, 'Bob', 'bob@example.com');
+INSERT INTO "users" ("id", "name", "email") VALUES (4, 'Diane', 'diane@example.com');
```

---

## Team Onboarding & Build Automation

After a fresh `git clone`, teammates run a single command once:

```bash
python tools/git-sqlite/git_sqlite.py install --mode filter
```

This configures `.git/config`, installs auto-hydration hooks (`post-commit`, `post-merge`, `post-checkout`) and validation hooks (`pre-commit`, `pre-merge-commit`), and **automatically rebuilds all tracked `.db` files into binary SQLite** on disk.

To make onboarding completely foolproof across your team and CI, you can also run `git_sqlite.py hydrate --quiet` as a pre-build step—see ready-to-use examples for **.NET (MSBuild), Java (Maven & Gradle), Node.js, Make, IDEs, and CI/CD** in [`docs/integrations.md`](docs/integrations.md).

---

## Performance Snapshot

Measured on Windows (Python 3.11) with transactional temporary rebuilds:

| Dataset | `dump` (`.db` → SQL) | `load` (SQL → `.db`) | `.db` / SQL Size |
| :--- | :--- | :--- | :--- |
| **5,000 rows** | `0.010 s` | `0.014 s` | 0.3 MB / 0.6 MB |
| **50,000 rows** | `0.098 s` | `0.122 s` | 2.9 MB / 6.1 MB |
| **100,000 rows** | `0.185 s` | `0.242 s` | 5.7 MB / 12.1 MB |
| **450,000 rows** *(3 tables + 3 indexes)* | `1.11 s` | `2.20 s` | 90.7 MB / 129.0 MB |

- When `.db` files are unchanged, `git status` takes **~0 ms** (Git's stat cache skips filters entirely).
- Packed `.git/` storage for text SQL is typically **> 90% smaller** than binary `.db` history (e.g., **6.5 MB** packed for 2 commits of the 90.7 MB database above).

---

## Documentation

- [Architecture & Internals](docs/architecture.md) — `clean`/`smudge` pipeline, deterministic canonical SQL format, types/triggers/FKs, legacy commit compatibility, `binary` mode, benchmarks, and GitHub/GitLab/Bitbucket file-size limits.
- [Merging & Conflict Resolution](docs/conflict-resolution.md) — Step-by-step walkthrough for automatic merges and resolving true row conflicts in any editor or IDE.
- [Stack, IDE & CI/CD Integrations](docs/integrations.md) — Ready-to-use snippets for .NET (MSBuild), Java (Maven & Gradle), Node.js, Makefiles, Visual Studio / VS Code / JetBrains tips, `WAL` vs `DELETE` journal modes, and CI pipelines.
- [Contributing](CONTRIBUTING.md) — Design principles and test instructions.

---

## CLI Reference

```bash
# Configure a Git repository (--mode filter | binary)
python git_sqlite.py install --mode filter [--copy-into-repo] [--renormalize]

# Dump a .db file to deterministic canonical SQL
python git_sqlite.py dump app.db [app.sql]

# Rebuild a binary .db file from SQL
python git_sqlite.py load app.sql app.db

# Convert any SQL-text .db files in the working tree back to binary SQLite
python git_sqlite.py hydrate [files...]

# Verify tracked .db files are valid binary SQLite (useful for CI / pre-build checks)
python git_sqlite.py check [files...]

# Validate the databases stored in Git: they must load (UNIQUE / NOT NULL / CHECK),
# have no foreign key violations, and be canonical. Use it in CI on pull requests.
python git_sqlite.py verify [--staged | --rev REV] [--no-foreign-keys] [files...]
```

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

The test suite verifies canonical round-tripping across all SQLite types/schema features (including `BLOB`, multiline/`\0` strings, generated columns, `WITHOUT ROWID`, foreign keys, views, indexes, triggers, `PRAGMA` metadata, and 10k-row tables) alongside real end-to-end Git workflows (`filter` mode, `binary` mode, Windows `core.autocrlf=true`, auto-merges, conflict resolution, migration, and fresh clones).

---

## License

Released under the [MIT License](LICENSE).
