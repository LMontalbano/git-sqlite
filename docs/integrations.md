# Stack, IDE & CI/CD Integrations

`git-sqlite` is completely language- and framework-agnostic. This guide shows practical examples for automating database hydration across popular build systems, IDEs, and CI/CD pipelines.

---

## Why Automate Hydration on Build?

After a fresh `git clone`, Git does not activate repository-defined `clean`/`smudge` filters until the developer runs the one-time setup command:

```bash
python tools/git-sqlite/git_sqlite.py install --mode filter
```

If someone forgets that step and runs the app immediately, the `.db` file on disk still holds SQL text instead of binary SQLite (`file is not a database`). Adding a lightweight pre-build hook calling `hydrate --quiet` (or `check --quiet`) guarantees teammates and CI runners never hit that error.

---

## Build System Examples

### .NET (MSBuild / Visual Studio / Rider)

Copy [`templates/Directory.Build.targets`](../templates/Directory.Build.targets) to the root of your solution (next to your `.sln` / `.slnx`). Before every build (`BeforeBuild`), MSBuild automatically hydrates any unhydrated `.db` files (or fails with a clear message if `<GitSqliteAutoHydrate>false</GitSqliteAutoHydrate>`).

### Java — Maven (`pom.xml`)

Use `exec-maven-plugin` during the `initialize` phase (before `compile` and `test`):

```xml
<plugin>
  <groupId>org.codehaus.mojo</groupId>
  <artifactId>exec-maven-plugin</artifactId>
  <version>3.5.0</version>
  <executions>
    <execution>
      <id>git-sqlite-hydrate</id>
      <phase>initialize</phase>
      <goals>
        <goal>exec</goal>
      </goals>
      <configuration>
        <executable>python3</executable>
        <arguments>
          <argument>tools/git-sqlite/git_sqlite.py</argument>
          <argument>hydrate</argument>
          <argument>--quiet</argument>
        </arguments>
      </configuration>
    </execution>
  </executions>
</plugin>
```

*(On Windows, use `python` or pass `-Dpython.exec=python`.)*

### Java / Kotlin — Gradle (`build.gradle.kts`)

```kotlin
val hydrateSqlite by tasks.registering(Exec::class) {
    val py = if (System.getProperty("os.name").lowercase().contains("win")) "python" else "python3"
    commandLine(py, "tools/git-sqlite/git_sqlite.py", "hydrate", "--quiet")
}

tasks.named("processResources") {
    dependsOn(hydrateSqlite)
}
```

### Node.js / TypeScript (`package.json`)

```json
{
  "scripts": {
    "db:hydrate": "python tools/git-sqlite/git_sqlite.py hydrate --quiet",
    "prepare": "npm run db:hydrate",
    "pretest": "npm run db:hydrate"
  }
}
```

### Python / C / Go / Generic (`Makefile`)

```makefile
.PHONY: setup hydrate test

setup:
	python3 tools/git-sqlite/git_sqlite.py install --mode filter

hydrate:
	python3 tools/git-sqlite/git_sqlite.py hydrate --quiet

test: hydrate
	pytest
```

---

## IDE Tips (Visual Studio, VS Code, JetBrains)

Most modern IDEs execute `git` under the hood, so **Commit, Push, Pull, Checkout, Merge, Rebase, Stash, History diffs, and 3-way Merge Conflict Editors** work directly through the GUI without touching a terminal.

Because `git_sqlite.py install` writes the **absolute path** to your Python interpreter into `.git/config`, embedded Git environments (like Visual Studio's bundled Git) always locate Python cleanly.

### Visual Studio Tip: Viewing Uncommitted Diffs

- In Visual Studio's **Git Changes** window, double-clicking an **unstaged** `.db` file (*Changes* → *Compare with Unmodified*) compares the SQL blob from `HEAD` against the raw binary `.db` on disk, which can show a binary warning on the right pane.
- **Workaround (GUI-only, no terminal)**: click **`+` (Stage)** on the `.db` file first, then double-click it under **Staged Changes**. Visual Studio then compares `HEAD` (SQL) against the staged index blob (SQL) and displays a clean side-by-side SQL diff!
- Also make sure to stop debugging (`Shift+F5`) before switching branches or pulling so your app does not hold a file lock on the `.db` file.

---

## SQLite Journal Mode Best Practices

For Git-tracked databases, prefer SQLite's default **`DELETE`** journal mode over `WAL` so changes are always flushed into the main `.db` file rather than sitting in an untracked `*.db-wal` sidecar:

```sql
PRAGMA journal_mode = DELETE;
```

If your application uses `WAL` mode at runtime, close connections or run a checkpoint before committing:

```sql
PRAGMA wal_checkpoint(TRUNCATE);
```

*(If a non-empty `*.db-wal` file exists during `git add`, `git-sqlite` prints a warning to `stderr`.)*

---

## CI/CD Pipelines

In CI pipelines that only build and test (no commits), you do not need to configure Git filters—simply run `hydrate` after checkout.

On pull requests, also run `verify`: it checks the databases of the checked-out revision (the PR merge result) and fails when a text-clean merge produced an invalid database (duplicate `UNIQUE` values, broken foreign keys). Make it a required check so the merge button cannot land such a database:

```yaml
- name: Verify SQLite databases stored in Git
  run: python tools/git-sqlite/git_sqlite.py verify
```

### GitHub Actions

```yaml
- uses: actions/checkout@v4
- uses: actions/setup-python@v5
  with:
    python-version: "3.12"
- name: Hydrate SQLite databases
  run: python tools/git-sqlite/git_sqlite.py hydrate
```

### GitLab CI (`.gitlab-ci.yml`)

```yaml
before_script:
  - python3 tools/git-sqlite/git_sqlite.py hydrate
```

### Bitbucket Pipelines (`bitbucket-pipelines.yml`)

```yaml
script:
  - python3 tools/git-sqlite/git_sqlite.py hydrate
```

### Azure Pipelines (`azure-pipelines.yml`)

```yaml
steps:
  - checkout: self
  - task: UsePythonVersion@0
    inputs:
      versionSpec: "3.12"
  - script: python tools/git-sqlite/git_sqlite.py hydrate
    displayName: "Hydrate SQLite databases"
```
