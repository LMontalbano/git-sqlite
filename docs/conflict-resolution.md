# Guide des merges et résolution de conflits

Ce guide illustre le quotidien avec `git-sqlite` en mode `filter`, aussi bien pour les fusions automatiques que pour les vrais conflits.

---

## Cas 1 : Fusion automatique (sans conflit)

Supposons que deux développeurs partent de `main` :
- **Branche `feature/users`** ajoute un utilisateur dans la table `users`.
- **Branche `feature/products`** ajoute un produit dans la table `products` (ou modifie une autre ligne de `users`).

Résultat :
- **Dans une Pull Request (GitHub / GitLab / Azure DevOps)** : la PR affiche le diff SQL exact de chaque branche et le bouton **Merge** est vert — aucun conflit !
- **En local (`git merge feature/users`)** : Git fusionne automatiquement le SQL, exécute le filtre `smudge`, et votre `app.db` sur disque est immédiatement une base SQLite binaire valide contenant les changements des deux branches.

---

## Cas 2 : Vrai conflit (deux branches modifient la même ligne)

Supposons que les deux branches ont modifié `users` pour `id = 1` :
- `branch-b` (votre branche) a mis `'Alice-B'`
- `branch-a` (branche entrante) a mis `'Alice-A'`

### Étape 1 : Git signale un conflit texte classique

```text
$ git merge branch-a
Auto-merging app.db
CONFLICT (content): Merge conflict in app.db
Automatic merge failed; fix conflicts and then commit the result.
```

### Étape 2 : Ouvrir `app.db` dans votre IDE (Visual Studio, Rider, VS Code)

Pendant la résolution, `app.db` contient le SQL lisible avec les marqueurs Git standards :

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

Vous pouvez utiliser exactement les mêmes outils de merge que pour un fichier `.cs` (outil 3-voies de Visual Studio, Rider, VS Code, etc.) pour choisir ou combiner la ligne finale :

```sql
INSERT INTO "users" ("id", "name", "email") VALUES (1, 'Alice-AB', 'alice@example.com');
```

### Étape 3 : (Optionnel) Tester la base avant de commiter

Si vous souhaitez lancer votre application ou vos tests avant de finaliser le commit de merge :

```bash
python tools/git-sqlite/git_sqlite.py hydrate app.db
```

### Étape 4 : Valider et commiter

```bash
git add app.db
git commit
```

Ce qui se passe automatiquement :
1. **`git add app.db`** déclenche le filtre `clean` : votre SQL résolu est chargé dans SQLite en mémoire pour vérifier qu'il n'y a **aucune erreur de syntaxe ni violation de contrainte** (clé primaire dupliquée, virgule manquante, etc.). En cas d'erreur, `git add` échoue avec un message clair !
2. **`git commit`** enregistre le merge, puis le hook `post-commit` exécute `hydrate --quiet` : `app.db` redevient immédiatement un vrai fichier `.db` binaire SQLite et `git status` reste propre (`working tree clean`).

---

## Cas 3 : Conflit en mode `binary`

Si vous utilisez le mode `binary` (`--mode binary`), le merge driver 3-voies écrit également les marqueurs de conflit SQL dans `app.db`. Après avoir résolu les marqueurs dans votre éditeur, exécutez simplement :

```bash
python tools/git-sqlite/git_sqlite.py hydrate app.db
git add app.db
git commit
```
