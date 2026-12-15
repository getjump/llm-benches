#!/usr/bin/env bash
# Prepare a fresh llm-benches worktree. No dependencies need installing:
# build.py runs on system python3 and segno is optional; tests use node:test.
set -euo pipefail
W="${1:-$PWD}"
cd "$W"
echo "ready: llm-benches worktree ready in $W"
