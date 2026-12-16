#!/bin/sh
set -eu
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
cd "$HERE"
PY=${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}
if [ ! -x obsidian_memory/embed-macos ]; then
  xcrun swiftc -O obsidian_memory/Embed.swift -o obsidian_memory/embed-macos
fi
export PYTHONDONTWRITEBYTECODE=1
"$PY" -m unittest discover -s tests -p 'test*.py' -v
"$PY" tests/integration.py
