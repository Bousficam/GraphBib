#!/bin/sh
# Run a repo Python script with the project venv, else the system Python.
# Silent when no Python works: a hook must never block a session.
cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0
for py in .venv/Scripts/python.exe .venv/bin/python python3 python; do
  "$py" -c "" >/dev/null 2>&1 && { "$py" "$@" 2>/dev/null; exit 0; }
done
exit 0
