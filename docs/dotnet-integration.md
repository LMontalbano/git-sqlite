# Intégration .NET, Visual Studio, Rider et CI/CD

Ce guide explique comment intégrer `git-sqlite` dans une solution **.NET / C#** (EF Core, Dapper, `Microsoft.Data.Sqlite`, tests d'intégration) pour que toute l'équipe travaille sans friction.

---

## 1. Intégration dans votre dépôt .NET

Depuis la racine de votre dépôt .NET :

```powershell
# Installe git_sqlite.py dans tools/git-sqlite/, configure .gitattributes/.gitignore
# et convertit les .db déjà versionnés en SQL canonique dans Git
& "chemin\vers\git-sqlite\setup.ps1" -RepoPath . -CopyIntoRepo -Renormalize
```

Puis copiez [`templates/Directory.Build.targets`](../templates/Directory.Build.targets) à la racine de votre solution (à côté de votre fichier `.sln` / `.slnx`).

Commitez l'ensemble :
```powershell
git add .
git commit -m "Configure git-sqlite for SQLite databases"
```

---

## 2. Pourquoi `Directory.Build.targets` est indispensable en équipe

Lorsqu'un collègue clone le dépôt pour la première fois (`git clone ...`), Git n'exécute pas encore les filtres locaux tant que `install` n'a pas été lancé. Le fichier `app.db` sur disque contient alors temporairement le SQL texte, ce qui provoquerait l'erreur `SQLite Error 26: 'file is not a database'` à l'exécution.

Avec `Directory.Build.targets` à la racine de la solution :
- Dès que le développeur lance **`dotnet build`**, **Visual Studio (F5)** ou **JetBrains Rider**, la cible MSBuild `GitSqliteEnsureHydrated` s'exécute avant la compilation.
- Par défaut (`GitSqliteAutoHydrate=true`), elle appelle `git_sqlite.py hydrate --quiet` et reconstruit automatiquement tous les `.db` binaires !
- Si vous préférez bloquer le build avec un message explicite plutôt qu'hydrater silencieusement, passez `<GitSqliteAutoHydrate>false</GitSqliteAutoHydrate>` (qui exécutera `git_sqlite.py check`).

---

## 3. Configuration SQLite recommandée côté C# / EF Core

Pour une base versionnée dans Git, évitez de laisser des transactions non fusionnées dans un fichier `-wal` :

- Utilisez le mode journal **`DELETE`** (mode par défaut de SQLite) dans votre chaîne de connexion ou lors de la préparation de la base :
  ```sql
  PRAGMA journal_mode = DELETE;
  ```
- Si votre application utilise le mode `WAL` en cours d'exécution, fermez proprement les connexions (`SqliteConnection.ClearAllPools()`) ou forcez un checkpoint avant de commiter vos modifications :
  ```csharp
  using var cmd = connection.CreateCommand();
  cmd.CommandText = "PRAGMA wal_checkpoint(TRUNCATE);";
  cmd.ExecuteNonQuery();
  ```

---

## 4. Pipelines CI/CD (GitHub Actions & Azure DevOps)

Dans vos pipelines qui exécutent des tests `.NET` ouvrant un fichier `.db` suivi dans Git, ajoutez simplement une étape `hydrate` après le checkout (inutile de configurer les filtres Git complets en CI si vous ne faites pas de commit) :

### GitHub Actions

```yaml
- uses: actions/checkout@v4
- uses: actions/setup-python@v5
  with:
    python-version: "3.12"
- name: Hydrate SQLite databases
  run: python tools/git-sqlite/git_sqlite.py hydrate
- name: Build & Test .NET
  run: dotnet test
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
  - task: DotNetCoreCLI@2
    inputs:
      command: "test"
```

> Note : si `Directory.Build.targets` est présent dans le dépôt avec `GitSqliteAutoHydrate=true` et que Python est installé sur l'agent CI, `dotnet build` / `dotnet test` hydratera déjà automatiquement les `.db` !
