#!/usr/bin/env bash
# llm-benches gate: rebuild the static site, then run the CLI tests against it.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
echo "gate: build ($PY build.py)"
"$PY" build.py
echo "gate: node --test cli/*.test.mjs"
node --test cli/*.test.mjs
echo "gate: ok"
