#!/usr/bin/env sh
# Installe et configure git-sqlite dans un dépôt Git (Linux / macOS / CI).
# Exemple : ./setup.sh --repo /chemin/vers/mon-repo --copy-into-repo --renormalize

set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if command -v python3 >/dev/null 2>&1; then
    PYTHON=python3
elif command -v python >/dev/null 2>&1; then
    PYTHON=python
else
    echo "Erreur : Python 3 est requis." >&2
    exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/git_sqlite.py" install "$@"
