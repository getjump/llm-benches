#!/usr/bin/env bash
# llm-benches sweep hook: only prune stale git worktree metadata.
# Leave .cache (OG renders), .venv and other local caches intact.
set -euo pipefail
cd "$(dirname "$0")/.."
git worktree prune
echo "cleanup: pruned worktrees (caches left intact)"
