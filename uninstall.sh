#!/bin/sh
set -eu
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PY=${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}
exec "$PY" "$HERE/manage.py" uninstall "$@"
