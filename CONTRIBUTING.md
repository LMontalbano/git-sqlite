# Contribuer à git-sqlite

Les contributions (issues, améliorations de documentation, cas limites SQLite, pull requests) sont les bienvenues !

## Principes du projet

1. **Zéro dépendance externe** : `git_sqlite.py` doit rester un fichier unique autonome reposant exclusivement sur la bibliothèque standard Python 3 (`sqlite3`, `subprocess`, `pathlib`, etc.).
2. **Multi-plateforme** : tout changement doit fonctionner sur **Windows** (avec `core.autocrlf=true`), **Linux** et **macOS**.
3. **Déterminisme strict** : `dump_db(load_db(dump_db(db))) == dump_db(db)` doit toujours rester vrai octet par octet.

## Lancer la suite de tests

```bash
python -m unittest discover -s tests -v
```

Les tests couvrent :
- La sérialisation/désérialisation canonique de tous les types et objets SQLite (tables, FK, colonnes générées, `WITHOUT ROWID`, vues, index, triggers, `PRAGMA`).
- Des scénarios Git end-to-end réels (filtres `clean`/`smudge`, `git diff`, `git blame`, auto-merge entre branches, résolution manuelle de conflit + auto-hydratation, migration `--renormalize`, checkout de commits binaires historiques, clone frais, et mode `binary`).

## Proposer une Pull Request

1. Forkez le dépôt et créez une branche dédiée (`git checkout -b feat/mon-amelioration`).
2. Ajoutez ou mettez à jour les tests dans `tests/test_git_sqlite.py`.
3. Vérifiez que tous les tests passent localement.
4. Ouvrez une Pull Request en décrivant le contexte et les cas testés.
