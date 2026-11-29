#!/usr/bin/env sh
# Installs and configures git-sqlite in a Git repository (Linux / macOS / CI).
# Example: ./setup.sh --repo /path/to/your-repo --copy-into-repo --renormalize

set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if command -v python3 >/dev/null 2>&1; then
    PYTHON=python3
elif command -v python >/dev/null 2>&1; then
    PYTHON=python
else
    echo "Error: Python 3 is required (standard library only, no external dependencies)." >&2
    exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/git_sqlite.py" install "$@"
