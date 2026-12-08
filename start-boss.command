#!/bin/bash
# Double-click on the MacBook (or run ./start-boss.command): installs once, then opens the panel.
set -e
cd "$(dirname "$0")"
PY=""
for candidate in python3.12 /opt/homebrew/bin/python3.12 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12; do
    if command -v "$candidate" >/dev/null 2>&1; then PY="$candidate"; break; fi
done
if [ -z "$PY" ]; then
    echo "Нужен Python 3.12: brew install python@3.12"
    exit 1
fi
if [ ! -x .venv-boss/bin/python ]; then
    echo "Первый запуск: ставлю зависимости начальника (несколько минут)…"
    "$PY" -m venv .venv-boss
fi
STAMP=.venv-boss/requirements.sha256
WANT=$(cat requirements-boss.txt requirements-ingest.txt | shasum -a 256 | cut -d' ' -f1)
if [ "$(cat "$STAMP" 2>/dev/null)" != "$WANT" ]; then
    .venv-boss/bin/python -m pip install --disable-pip-version-check -q -r requirements-boss.txt
    echo "$WANT" > "$STAMP"
fi
exec .venv-boss/bin/python -m farm.boss "$@"
