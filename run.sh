#!/bin/zsh
# Launch the Claude session fork UI in a native window. Pass --browser to use the default browser instead.
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || python3 -m venv --clear .venv
.venv/bin/python -c "import webview, yoyo, yaml, psutil" 2>/dev/null || .venv/bin/python -m pip install -q -r requirements.txt
exec .venv/bin/python app.py "$@"
