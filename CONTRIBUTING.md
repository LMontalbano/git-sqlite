# Contributing to git-sqlite

Contributions—bug reports, documentation improvements, SQLite edge cases, and pull requests—are very welcome!

## Design Principles

1. **Zero external dependencies**: `git_sqlite.py` must remain a single self-contained file using only the Python 3 standard library (`sqlite3`, `subprocess`, `pathlib`, etc.).
2. **Cross-platform**: Every change must work reliably on **Windows** (including `core.autocrlf=true`), **Linux**, and **macOS**.
3. **Strict determinism**: `dump_db(load_db(dump_db(db))) == dump_db(db)` must always hold byte-for-byte.

## Running the Test Suite

```bash
python -m unittest discover -s tests -v
```

The test suite covers:
- Canonical serialization/deserialization of all SQLite types and schema objects (tables, foreign keys, generated columns, `WITHOUT ROWID`, composite primary keys, tables without primary keys, views, indexes, triggers, and `PRAGMA` metadata).
- End-to-end Git integration scenarios (`clean`/`smudge` filters, `git diff`, `git blame`, cross-branch auto-merge, manual conflict resolution + auto-hydration, `--renormalize` migration, legacy binary commit checkout, fresh clone onboarding, and `binary` mode).

## Submitting a Pull Request

1. Fork the repository and create a dedicated branch (`git checkout -b feat/my-improvement`).
2. Add or update unit/integration tests in `tests/test_git_sqlite.py`.
3. Ensure all tests pass locally.
4. Open a Pull Request describing the motivation, behavior, and test coverage.
