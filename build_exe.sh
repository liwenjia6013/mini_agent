#!/usr/bin/env bash
# Build a single-file mini_agent executable with PyInstaller (macOS / Linux).
#
# PyInstaller is a BUILD-time tool only: the output binary is self-contained and
# has zero runtime dependencies. It lives in a throwaway venv (.build-venv), never
# in the project's runtime environment.
#
# Overrides:
#   PYTHON     base interpreter (default python3)
#   PIP_INDEX  pip index URL (default Aliyun mirror)
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
VENV=".build-venv"
PIP_INDEX="${PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple/}"

if [ ! -x "$VENV/bin/python" ]; then
    "$PYTHON" -m venv "$VENV"
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"

python -m pip install --upgrade pip -i "$PIP_INDEX"
python -m pip install "pyinstaller>=6.0" -i "$PIP_INDEX"

pyinstaller --clean --noconfirm mini_agent.spec

echo
echo "Done. Output: $(pwd)/dist/mini_agent"
echo "Run it: ./dist/mini_agent   (or double-click)"
