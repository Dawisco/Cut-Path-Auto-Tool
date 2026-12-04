#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python3" ] || ! .venv/bin/python3 -c "import pikepdf, PySide6.QtWidgets" >/dev/null 2>&1; then
  echo "Setting up local Python environment (.venv)..."
  rm -rf .venv
  python3 -m venv .venv
  .venv/bin/python3 -m pip install -r requirements.txt
fi

.venv/bin/python3 prepress_gui.py "$@"
