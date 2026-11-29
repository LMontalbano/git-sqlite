# Merging & Conflict Resolution Guide

This guide walks through day-to-day merges with `git-sqlite` in `filter` mode—both automatic conflict-free merges and true conflicts when two branches edit the exact same row.

---

## Case 1: Automatic Merge (No Conflict)

Suppose two developers branch off `main`:
- **`feature/users`** adds or edits rows in the `users` table.
- **`feature/products`** adds or edits rows in the `products` table (or different rows in `users`).

Result:
- **In Pull Requests / Merge Requests** (GitHub, GitLab, Bitbucket, Azure DevOps): the PR displays the exact SQL diff for each branch and **auto-merges cleanly with zero conflicts**.
- **Locally (`git merge feature/users`)**: Git merges the canonical SQL, invokes `smudge`, and your local `app.db` is immediately a valid binary SQLite database containing both branches' changes.

---

## Case 2: True Conflict (Same Row Edited on Both Branches)

Suppose both branches modified `id = 1` in `users`:
- `branch-b` (current branch) changed the name to `'Alice-B'`
- `branch-a` (incoming branch) changed the name to `'Alice-A'`

### Step 1: Git Reports a Standard Text Conflict

```text
$ git merge branch-a
Auto-merging app.db
CONFLICT (content): Merge conflict in app.db
Automatic merge failed; fix conflicts and then commit the result.
```

### Step 2: Resolve `app.db` in Your Editor or IDE

During conflict resolution, `app.db` contains readable SQL with standard Git conflict markers:

```sql
-- ============================================================================
-- TABLE: users
-- ============================================================================
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT UNIQUE
);

<<<<<<< HEAD
INSERT INTO "users" ("id", "name", "email") VALUES (1, 'Alice-B', 'alice@example.com');
=======
INSERT INTO "users" ("id", "name", "email") VALUES (1, 'Alice-A', 'alice@example.com');
>>>>>>> branch-a
INSERT INTO "users" ("id", "name", "email") VALUES (2, 'Bob', 'bob@example.com');
```

Open `app.db` in **VS Code, Visual Studio, IntelliJ IDEA, JetBrains Rider, Vim**, or any 3-way merge tool—and resolve the conflict just like any source code file:

```sql
INSERT INTO "users" ("id", "name", "email") VALUES (1, 'Alice-AB', 'alice@example.com');
```

### Step 3: *(Optional)* Test Before Committing

If you want to run your application or test suite against the resolved database *before* creating the merge commit:

```bash
python tools/git-sqlite/git_sqlite.py hydrate app.db
```

### Step 4: Stage and Commit Normally

```bash
git add app.db
git commit
```

What happens automatically:
1. **`git add app.db`** triggers the `clean` filter, which loads your resolved SQL into an in-memory SQLite database to **validate syntax and constraints** (duplicate primary keys, missing commas, invalid SQL are caught immediately!).
2. **`git commit`** records the merge commit, and the `post-commit` hook runs `hydrate --quiet`—immediately turning `app.db` back into a genuine binary SQLite file while keeping `git status` clean.

---

## Case 3: Conflicts in `binary` Mode

If you use `--mode binary`, the custom 3-way merge driver also writes readable SQL with conflict markers into `app.db`. After resolving the markers in your editor, run:

```bash
python tools/git-sqlite/git_sqlite.py hydrate app.db
git add app.db
git commit
```
