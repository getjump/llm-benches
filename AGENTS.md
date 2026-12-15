# AGENTS.md — llm-benches

Static site + JSON API for LLM benchmark results (https://bench.getjump.me).
Read `README.md` for data formats, exports, API endpoints and deploy notes.

## Commands

- Setup a fresh worktree: `scripts/worktree-ready.sh`
- All checks: `scripts/gate.sh` (runs `build.py`, then `node --test cli/*.test.mjs`)
- Build: `.venv/bin/python build.py` (or `python3 build.py`; `segno` is optional)
- CLI tests: `node --test cli/*.test.mjs` (after a build)
- Exports: `python3 scripts/export_bbeh.py`, `python3 scripts/snapshot_prices.py`, etc.

## Boundaries

- One issue = one branch = one PR. Never push to the default branch.
- Never merge your own PR; `READY` comes from the reviewer or the lead.
- Do not deploy to Cloudflare Pages/D1 (`wrangler pages deploy`, `wrangler d1 ... --remote`) or change production counters; deploy is owner-approved.
- `data/archive/<id>@<version>.json` is frozen: never edit it; publish a new version instead.
- Benchmark data is aggregate-only: never commit case files, bug-class names, model answers or raw task texts.
- Do not edit donation addresses/links in `data/site.json` or bindings in `wrangler.toml` without owner approval.
- Do not read/edit secrets or `.env`; `.venv`, `.cache` and `public/` are generated/ignored.
- Touch only your worktree; do not create another with `git worktree add`.
- Do not run `kill`, `pkill`, `killall`; use `agent-fleet kill` or `scripts/cleanup.sh`.

## Definition of done

- `scripts/gate.sh` exits 0.
- Tests cover the changed behavior; aggregate-only data rules respected.
- PR body names the issue, the change, and the evidence (commands + results).
