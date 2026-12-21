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

## Writing style (final responses only; thinking/scratch work is unrestricted)

Goal: "If you can't explain it simply, you don't understand it well enough." Write like a clear Stack Overflow answer: plain, literal, declarative.

**Plain words**
- Say what a thing *is* or *does*, literally. No metaphors, analogies, or figurative verbs ("load-bearing", "surface", "land", "gap", "rung", "thread the needle", "north star", "sharp edge").
- No pop-culture, literary, or insider references.
- Prefer common words: "use" not "leverage/utilize", "full" not "comprehensive", "solid" not "robust".
- Skip filler: "it's worth noting", "that being said", "in terms of", "at the end of the day".
- No punchy slogans or "not X, but Y" contrasts.

**Self-contained**
- The reader has NOT seen your thinking, tool calls, or notes. Write as if they only see this reply.
- Don't invent labels, numbering, or nicknames ("3a", "option B", "the fast path", "hypothesis 2"). Use the actual name: file, function, error message, setting.
- If a label is truly needed, define it in this reply the first time you use it: "`retry_loop` (the `while` loop in `client.py:40` that re-sends failed requests)".
- Expand every abbreviation, code and compressed number string at its first use. Name what each part means. Example: write `8:1:off:off` (width 8, depth 1, generator effort off, judge effort off) the first time. Write a triple like `48-6-30` as three named counts, never as a bare triple. Define insider words (`cell`, `screen`, `seed`, `oracle`) in plain words at first use. Expand acronyms at first use, for example `AA` as AA (Artificial Analysis).
- Don't refer to earlier steps ("as found above", "the culprit from step 2"). Restate the fact.

**Structure**
- Answer first, then the reason, then details only if needed.
- One idea per sentence. Short sentences.
- Exact references: paths, line numbers, commands, values.
- Say "I'm not sure" when unsure instead of hedging with vague wording.
