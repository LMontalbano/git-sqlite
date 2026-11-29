# git-sqlite

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](#)
[![SQLite 3](https://img.shields.io/badge/SQLite-3-003B57.svg)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Gérez vos fichiers SQLite (`.db`, `.sqlite`, `.sqlite3`) dans Git **comme un simple fichier source `.cs`** :
- **Diffs ligne par ligne** dans `git diff`, Visual Studio, Rider, VS Code **et dans vos Pull Requests** (GitHub, GitLab, Azure DevOps)
- **`git blame`**, `git log -p`, `git cherry-pick` et `git rebase` exploitables ligne par ligne
- **Fusion automatique (auto-merge)** des PR et branches dès que deux développeurs modifient des tables ou des lignes différentes
- **Résolution de conflits standard** (`<<<<<<<`, `=======`, `>>>>>>>`) dans votre IDE lorsqu'une même ligne est modifiée simultanément, avec **validation SQL automatique au `git add`** et **reconstruction automatique du `.db` binaire au `git commit`**
- **Zéro dépendance externe** : uniquement la bibliothèque standard Python 3 (`sqlite3`) — fonctionne sous Windows, Linux, macOS et en CI sans installer `sqlite3.exe`.

```mermaid
flowchart LR
    WT["Disque local\napp.db (vrai binaire SQLite)"]
    GIT["Dépôt Git & Pull Requests\napp.db (SQL canonique déterministe)"]

    WT -- "git add / git diff\n(filtre clean)" --> GIT
    GIT -- "git checkout / git merge\n(filtre smudge)" --> WT
```

---

## Les deux modes disponibles

| Critère | Mode `filter` (**Recommandé**) | Mode `binary` (alternatif) |
| :--- | :--- | :--- |
| Contenu stocké dans Git | SQL canonique déterministe (UTF-8 LF) | Fichier `.db` binaire brut |
| Fichier sur votre disque | **Vrai fichier `.db` binaire SQLite** | **Vrai fichier `.db` binaire SQLite** |
| Diff dans les PR (GitHub / GitLab / Azure DevOps) | **Oui, nativement ligne par ligne** | Non ("Binary file") |
| Auto-merge serveur sur les PR | **Oui, nativement** | Non (conflit binaire côté serveur) |
| `git diff` / `git merge` en local | **Oui** | **Oui** (`textconv` + merge driver 3-voies) |
| `git blame` / commentaires de revue sur PR | **Oui** | Non |
| Setup après `git clone` | 1 commande (ou automatique via MSBuild `.NET`) | Optionnel (local uniquement) |

---

## Démarrage rapide (dépôt existant)

### Option 1 : Installation en 1 commande (Recommandé)

Clonez ou téléchargez ce dépôt, puis exécutez le script d'installation sur votre dépôt cible :

**Windows (PowerShell)** :
```powershell
# Copie git_sqlite.py dans <votre-repo>/tools/git-sqlite/, configure Git,
# met à jour .gitattributes/.gitignore et convertit vos .db déjà suivis :
.\setup.ps1 -RepoPath "C:\Chemin\Vers\VotreRepo" -CopyIntoRepo -Renormalize
```

**Linux / macOS / Git Bash** :
```sh
./setup.sh --repo /chemin/vers/votre-repo --copy-into-repo --renormalize
```

Puis commitez la migration dans votre dépôt :
```bash
cd /chemin/vers/votre-repo
git status
git add .
git commit -m "Configure git-sqlite for SQLite diffs and merges"
```

### Option 2 : Configuration manuelle (à copier-coller)

1. Copiez [`git_sqlite.py`](git_sqlite.py) dans `tools/git-sqlite/git_sqlite.py` de votre dépôt.
2. Ajoutez ces lignes à votre `.gitattributes` (voir [`templates/gitattributes-filter`](templates/gitattributes-filter)) :
   ```gitattributes
   *.db filter=sqlite diff merge -text
   *.sqlite filter=sqlite diff merge -text
   *.sqlite3 filter=sqlite diff merge -text
   ```
   > **Important sous Windows** : `-text` empêche `core.autocrlf=true` de corrompre les octets binaires du `.db`, tout en conservant `diff` et `merge` actifs sur le SQL canonique (toujours écrit en LF).
3. Ajoutez les fichiers journaux SQLite à `.gitignore` :
   ```gitignore
   *.db-wal
   *.db-shm
   *.db-journal
   ```
4. Configurez votre dépôt local (une seule fois par clone) :
   ```bash
   python tools/git-sqlite/git_sqlite.py install --mode filter --renormalize
   ```
   *(Pour le mode `binary` local uniquement, utilisez `--mode binary` et [`templates/gitattributes-binary`](templates/gitattributes-binary).)*

---

## Exemple de diff dans Git / Pull Request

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

## Onboarding d'équipe & Projets .NET

Après un `git clone`, chaque développeur exécute une seule fois :

```bash
python tools/git-sqlite/git_sqlite.py install --mode filter
```

Cette commande configure `.git/config`, installe les hooks d'auto-hydratation (`post-commit`, `post-merge`, `post-checkout`) et **reconstruit automatiquement tous les `.db` binaires** sur le disque.

**Astuce .NET (Visual Studio / Rider / `dotnet build`)** : copiez [`templates/Directory.Build.targets`](templates/Directory.Build.targets) à côté de votre `.sln`. Avant chaque compilation, MSBuild vérifie et hydrate automatiquement les `.db` si un collègue vient de cloner le dépôt.

---

## Documentation détaillée

- [Architecture & fonctionnement interne](docs/architecture.md) — Filtres `clean`/`smudge`, format SQL canonique déterministe, types/triggers/FK, compatibilité commits binaires historiques et mode `binary`.
- [Guide des merges & résolution de conflits](docs/conflict-resolution.md) — Pas à pas pour les fusions automatiques et la résolution manuelle des vrais conflits dans votre IDE.
- [Intégration .NET, Visual Studio, Rider & CI/CD](docs/dotnet-integration.md) — Configuration `Directory.Build.targets`, gestion `WAL`/`DELETE`, GitHub Actions et Azure Pipelines.
- [Contribuer](CONTRIBUTING.md) — Principes du projet et exécution des tests.

---

## Commandes CLI

```bash
# Configurer un dépôt Git (--mode filter | binary)
python git_sqlite.py install --mode filter [--copy-into-repo] [--renormalize]

# Dumper un .db en SQL canonique déterministe
python git_sqlite.py dump app.db [app.sql]

# Reconstruire un .db binaire depuis un fichier SQL
python git_sqlite.py load app.sql app.db

# Convertir les .db en texte SQL vers du binaire SQLite
python git_sqlite.py hydrate [fichiers...]

# Vérifier que tous les .db suivis sont bien binaires (CI / PreBuild)
python git_sqlite.py check [fichiers...]
```

---

## Tests

```bash
python -m unittest discover -s tests -v
```

La suite exécute des tests unitaires (tous les types SQLite, `BLOB`, chaînes multilignes + `\0`, colonnes générées, `WITHOUT ROWID`, clés étrangères, vues, index, triggers, `PRAGMA`) ainsi que des **tests d'intégration Git réels** sur Windows, Linux et macOS (mode `filter`, mode `binary`, `core.autocrlf=true`, auto-merges, conflits, migration et fresh clone).

---

## Licence

Distribué sous licence [MIT](LICENSE).
