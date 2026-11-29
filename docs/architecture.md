# Architecture & Fonctionnement interne

Ce document explique comment `git-sqlite` transforme un fichier binaire SQLite (`.db`) en un artefact versionnable aussi proprement qu'un fichier source texte, tout en conservant une base SQLite binaire 100 % native sur votre poste de travail.

---

## 1. Pipeline Git en mode `filter` (recommandé)

En mode `filter`, `.gitattributes` associe les fichiers `.db` à un filtre Git `clean`/`smudge` :

```gitattributes
*.db filter=sqlite diff merge -text
```

```mermaid
flowchart LR
    WT["Working Tree\napp.db (binaire SQLite)"]
    IDX["Index & Dépôt Git\napp.db (SQL canonique LF)"]
    PR["GitHub / GitLab / Azure DevOps\nDiff PR, Blame, Auto-Merge"]

    WT -- "git add / git diff\n(filtre clean)" --> IDX
    IDX -- "git checkout / git merge\n(filtre smudge)" --> WT
    IDX <--> PR
```

### Pourquoi `-text` avec `diff` et `merge` ?

Sous Windows, `core.autocrlf=true` convertit automatiquement `\n` en `\r\n` lors du checkout. Si `text` était actif sur `*.db`, Git risquerait d'altérer les fins de ligne avant/après le filtre.
- `-text` interdit à Git toute réécriture CRLF/LF.
- `diff` indique à Git de traiter le blob nettoyé comme du texte pour les diffs.
- `merge` active la fusion 3-voies texte standard (localement **et** côté serveur PR).
- `git_sqlite.py clean` écrit toujours ses sorties en UTF-8 **LF** (`\n`) via `sys.stdout.buffer`.

---

## 2. Format du dump SQL canonique

Pour qu'un merge Git fonctionne sans faux conflits, **deux bases logiquement identiques doivent produire exactement le même texte SQL octet par octet**, quel que soit l'ordre dans lequel les lignes ont été insérées ou supprimées.

### Ordre déterministe des sections

1. **En-tête & PRAGMAs** :
   - `-- git-sqlite canonical dump v1`
   - `PRAGMA foreign_keys = OFF;` (évite tout échec de clé étrangère quel que soit l'ordre alphabétique des tables)
   - `PRAGMA user_version = ...;` et `PRAGMA application_id = ...;` (préservés s'ils sont non nuls — essentiel pour EF Core / migrations)
2. **Tables (ordre alphabétique)** :
   - `CREATE TABLE ...;` normalisé
   - Lignes immédiatement sous leur table en `INSERT INTO "table" ("col1", "col2") VALUES (...);`
   - Triées par **clé primaire** (`PRAGMA table_xinfo` avec `pk > 0`, y compris clés composites et `WITHOUT ROWID`), ou par toutes les colonnes s'il n'existe pas de PK explicite.
   - Les colonnes générées (`hidden == 2` virtuelles, `hidden == 3` stockées) sont exclues des `INSERT`.
3. **Vues** (ordre alphabétique)
4. **Index** (ordre alphabétique, en excluant les `sqlite_autoindex_*` gérés automatiquement par SQLite)
5. **Triggers** (ordre alphabétique) — **créés en dernier** afin qu'ils ne se déclenchent pas de manière parasite pendant la réinsertion des données lors d'un `smudge`.
6. `PRAGMA foreign_keys = ON;`

### Encodage sans perte sur une seule ligne

Chaque `INSERT` tient strictement sur **une ligne** afin que `git diff` et `git blame` fonctionnent au niveau de l'enregistrement :
- `NULL` → `NULL`
- `INTEGER` / `REAL` → représentation exacte (`repr(float)`, `9e999` / `-9e999` pour `±inf`)
- `BLOB` → littéral hexadécimal standard `X'deadbeef'`
- `TEXT` → guillemets simples échappés (`''`), et caractères `\r`, `\n`, `\0` encodés via concaténation SQLite standard (`'Ligne 1' || char(10) || 'Ligne 2'`)

### Gestion de `sqlite_sequence` (`AUTOINCREMENT`)

Par défaut, `sqlite_sequence` n'est pas exporté. Lorsque SQLite recharge les `INSERT INTO ...`, il met automatiquement à jour `sqlite_sequence` au `MAX(id)` de chaque table. Cela élimine la quasi-totalité des conflits inutiles lorsque deux branches insèrent chacune une ligne dans une table `AUTOINCREMENT`. Si vous avez strictement besoin de conserver la valeur de séquence après suppression du dernier `id`, utilisez `--include-sequence`.

---

## 3. Cas particuliers gérés automatiquement

| Scénario | Comportement de `git-sqlite` |
| :--- | :--- |
| **Checkout d'un ancien commit binaire** (avant l'adoption de `git-sqlite`) | `smudge` détecte l'en-tête magique `SQLite format 3\x00` et laisse passer le binaire intact. Les hooks vérifient `[ -f ... ]` pour ne jamais échouer si le script n'existait pas encore dans cet ancien commit. |
| **Résolution d'un conflit texte + `git add`** | `clean` détecte que l'entrée est du SQL texte (non binaire), la charge dans une base SQLite `:memory:` pour valider la syntaxe et les contraintes, puis ré-émet le SQL canonique. |
| **Ré-hydratation après `git commit`** | Les hooks `post-commit`, `post-merge` et `post-checkout` lancent `hydrate --quiet`, qui reconstruit le `.db` binaire sur disque puis rafraîchit le cache de statut de l'index Git **uniquement si** l'OID filtré est identique à l'index — `git status` reste parfaitement propre. |
| **Mode WAL actif** | Si un fichier `*.db-wal` non vide existe lors du `clean`, un avertissement est affiché sur `stderr` pour rappeler de fermer les connexions ou d'exécuter un checkpoint. |

---

## 4. Fonctionnement du mode `binary` (alternatif)

Si vous ne pouvez pas utiliser les filtres `clean`/`smudge` (ex. des outils externes téléchargent directement le `.db` brut depuis GitHub sans passer par Git) :
- `diff.sqlite.textconv` exécute `git_sqlite.py textconv <fichier>` pour afficher un diff SQL canonique dans `git diff` et `git log -p`.
- `merge.sqlite.driver` exécute `git_sqlite.py merge %O %A %B %P` :
  1. Dump les 3 versions (`BASE`, `OURS`, `THEIRS`) en SQL canonique temporaire.
  2. Appelle `git merge-file` pour effectuer une fusion 3-voies ligne par ligne.
  3. En cas de succès, reconstruit immédiatement le `.db` binaire fusionné dans `%A`.
  4. En cas de conflit réel, écrit le SQL annoté des marqueurs de conflit dans `%A` et retourne `1`.

---

## 5. Performances & bases volumineuses

- **Stat cache Git** : tant que votre `.db` n'a pas été modifié localement (ou entre deux branches lors d'un `checkout`/`pull`), Git ne déclenche ni `clean` ni `smudge` (~0 ms).
- **Reconstruction transactionnelle rapide (`_execute_sql_fast`)** : lors de la reconstruction d'un `.db` dans un fichier temporaire, `git-sqlite` exécute le script SQL dans une **transaction unique** avec `PRAGMA synchronous = OFF`, `PRAGMA journal_mode = MEMORY`, `PRAGMA temp_store = MEMORY` et un cache de 64 Mo, puis repasse en `PRAGMA journal_mode = DELETE` avant le remplacement atomique (`os.replace`). Cela élimine les `fsync` par `INSERT` sans aucune modification du format SQL ni du fichier `.db` final.
- **Ordres de grandeur mesurés** (Windows, Python 3.11, table 4 colonnes) :
  - `5 000` lignes : `dump` ~0,01 s / `load` ~0,014 s
  - `50 000` lignes (~2,9 Mo binaire) : `dump` ~0,10 s / `load` ~0,12 s
  - `100 000` lignes (~5,7 Mo binaire) : `dump` ~0,19 s / `load` ~0,24 s
