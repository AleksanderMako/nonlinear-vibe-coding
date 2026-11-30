#!/bin/zsh
# Launch the Claude session fork UI in a native window. Pass --browser to use the default browser instead.
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { python3 -m venv .venv && .venv/bin/pip install -q pywebview; }
exec .venv/bin/python app.py "$@"
