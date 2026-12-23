# llm-benches

Static site and JSON API for LLM benchmark results: https://bench.getjump.me

- `data/benchmarks/*.json` - aggregate-only benchmark exports, committed. No case files, bug-class names or model answers. `kind` selects the renderer: `secfix` (default) or `bbeh`.
- `data/models.json` - manual model entries: display name -> vendor, OpenRouter slug (`null` when not on OpenRouter) and models.dev canonical id. The overall index needs an entry only when the name does not match the OpenRouter list exactly; every other model is resolved automatically. `replaces` names the previous release of the same line within the same major version; see Overall index under Statistics.
- `data/external/openrouter-<date>.json` - OpenRouter model list with list prices, from `scripts/snapshot_prices.py`. The build uses the newest snapshot.
- `data/external/scores.json` - published third-party scores for the overall index: `families` (id, name, short, group `coding`/`general`, unit, url, optional `versions` preference order and `note`), `sources` keyed by host with a terms review (`verdict`: `yes`, `attribution-required`, `no`, `unclear`; `quote`; `note`; `terms_url`), `not_used` (benchmarks left out, with the reason) and `rows` (`model` or `openrouter`, `bench`, `version`, `variant`, `score`, `unit`, `source_url`, `source_kind`, `published`, `notes`; Terminal-Bench 4.1 rows also carry `cost_usd`, `trials` and `solved`, the actual bill of the run). A `version` is one published table (for example `4.1` for the official Terminal-Bench board, `4.0 Vals` for Vals AI's run). A row is dropped when its source host has no terms review, when the verdict is `no`, or when `source_kind` is `vendor-card`; `unclear` sources are kept and shown as unclear on the page. A dated snapshot is its own `model` name (`DeepSeek V4 Pro 0813`) so it resolves to its own OpenRouter slug. `version` set freezes `/archive/overall@<version>.json`.
- `data/site.json` - site metadata and donation addresses. An entry with `"address": null` is not rendered; `links` takes `{"label", "url", "live"}` for fiat donation pages, and an entry with `"live": false` is kept but not rendered (for a page that is not approved yet); `sponsor` is the sponsored-run offer.
- `data/changelog.json` - entries for `/changelog/` and `/feed.xml`, newest first within a date.
- `data/archive/<id>@<version>.json` - frozen copy of each published benchmark file. The build creates it once (exclusive create) and warns if the live data no longer matches; publish a new version instead of editing it. `version` is the benchmark's `version` field or, without one, its `date`.
- `data/fit-previous.json` - frozen intelligence vs cost points from the last catalog on the previous Artificial Analysis Intelligence Index version (v5.0.2, 2026-12-16). `/roles/` draws them as a separate orange line that can be switched off; scores of the two versions are not comparable.
- `scripts/refresh_scores.py` - refreshes the live tables in `data/external/scores.json` from Epoch AI, the official Terminal-Bench 4.1 board, Vals AI and LMArena. Archived tables are kept. `--dry-run` only prints the changes, `--show-missed` lists labels it could not match. It lists Terminal-Bench models that are missing in `data/models.json`. Use `--revision 2` when a table of the same date is already published. It refuses to write when a table loses more than 20% of its models.
- `scripts/refresh_decisions.py` - collects `data/decisions.json` for `/decisions/`: prices from the Vercel AI Gateway, OpenRouter and OpenCode Go catalogs, scores from the latest JevBench release and Decision Index, Pareto lines and picks. `--dry-run` only prints the summary. It refuses to write when more than 20% of the measured models disappear (`--force` overrides) and lists catalog models that are missing in the map.
- `data/external/decision-map.json` - edited by hand: which benchmark row describes which catalog model. Link a row only when the version is the same.
- `scripts/export_model_eval.py` - SQLite store of a model-eval v2 campaign -> `data/benchmarks/secfix-v2.json`.
- `scripts/export_bbeh.py` - aggregate run files from `~/Own/omp-trajectory-search` (BBEH search comparison, 84-configuration effort screen for 1017 and 1214, 16k follow-up) -> `data/benchmarks/bbeh-search-effort.json`. No task texts, gold answers or model outputs.
- `scripts/export_modelfit.mjs` - exports the modelfit catalog and role profile (`~/.cache/modelfit/catalog.json`, `~/.config/modelfit/profiles/openrouter-parreto.json`, calibration from `config.json`) to `data/fit.json`: role picks and Pareto sets, intelligence vs cost per task points and frontiers, plus a separate `uncensored` block for uncensored/abliterated models (Venice AI prices, base models, role picks and Pareto sets from modelfit's venice-parreto profile). It also collects live provider economics (omp/opencode configs, omp usage, provider APIs/docs) into `data/providers.json` (role picks and Pareto sets per provider) and `data/subscriptions.json` (subscription value ranking vs direct API prices). Plans in the public files are fixed reference plans (`REFERENCE_PLANS`), not the state of a live account, and the export stops if account data gets into its output. Needs a local modelfit checkout (`MODELFIT_DIR`, default `../modelfit` or `~/Own/modelfit`).
  Artificial Analysis drops older models from its leaderboard when a successor ships. For a model still in the catalog the export keeps the last measured AA Intelligence Index and cost per task from the previous `data/fit.json` (`--previous`), marks it `aa_carried` with the date in `aa_as_of`, and lists such models in `carried_aa`. The pure helpers are in `scripts/fit_lib.mjs` and tested in `cli/fit.test.mjs`.
- `scripts/auto_refresh.mjs` - daily automatic refresh, owner-approved on 2026-12-22. Run in a checkout used for nothing else: the launchd job `com.getjump.llm-benches-auto-refresh` (10:15) resets a git worktree under `~/Library/Application Support/llm-benches/auto-refresh/` to `origin/main` and runs it there. It refreshes the score tables (kept when a table gains or loses a model or a non-LMArena score changes; then prices are snapshotted and the overall index gets a new frozen version) and the modelfit export (kept when role picks, Pareto sets, the frontier, the model list or the subscription ranking change). It also refreshes `data/decisions.json`. If anything is kept, it adds a changelog entry, runs `scripts/gate.sh`, commits `data/` only, pushes to `main`, deploys with wrangler and checks the live JSON. It does not publish, and writes `latest.md` in the state folder, when the data looks wrong: cost moved from measured to estimated, a 3x cost jump, a 3-point intelligence jump, a new AA index version, a build warning, a failed gate, or a change outside `data/`. A suspicious change in the decision models holds back only `data/decisions.json`, and the other data is still published: a 3x price jump, a lost price, a 3-point score change, a lost score, a measured model that left every catalog, a pick without a model, or a new Decision Index version. `--dry-run` stops before the commit; `--accept-alarms` publishes after a person has read the report. A new model enters `/overall/` only when it is in `data/models.json`; the report lists models that are in a Terminal-Bench table and on OpenRouter but not in that file. A new decision model needs a row in `data/external/decision-map.json`; the report names it once.
- `build.py` - data -> `public/` (home page with a model per job, `/benchmarks/` listing every benchmark from `data/benchmarks/*.json`, `/data/` with the API, a page per benchmark under `/benchmarks/<id>/`, a page per model under `/models/`, a page per pair of models in a shared run under `/compare/`, `/roles/`, `/subscriptions/` with subscription value ranking and provider Pareto models, `/changelog/`, `feed.xml`, `sitemap.xml`, badges, OG images, `/api/v1/*`, `/archive/*`, `_headers`, `llms.txt`). Pareto frontiers, role picks (`ROLE_RULES`), 95% intervals, ties and the "Why this one" charts are computed here. The competitor table is `COMPARE_ROWS`, checked on `COMPARE_CHECKED`.
- `functions/`, `migrations/`, `wrangler.toml` - cookie-less counters for pages, API and CLI on Cloudflare D1, see Analytics.
- `scripts/metrics.py` - the counters, GitHub traffic and the gate checks for a window of days.
- `cli/llm-benches.mjs` - zero-dependency Node client (Node 18+) that writes the roles from `/api/v1/presets/roles.json` into omp or opencode configs; served at `/cli/llm-benches.mjs`. Tests: `node --test cli/` (run after a build: one test reads `public/`).
- `src/` - shared page shell (`page.html`), CSS, JS (tabs, sorting, tooltips, budget picker); home and benchmark pages are rendered by `build.py`.
- `page_markdown.py` - Markdown copy of each page from its HTML: `/decisions/` -> `/decisions.md`, `/` -> `/index.md`. `_headers` marks the copies `noindex`, the HTML page stays the canonical one.
- `src/fonts/` - Archivo (SIL Open Font License, `OFL.txt`): `archivo.woff2` for the site, two static `.ttf` files that `rsvg-convert` uses for the OG images. `src/icons/` - favicon files.
- Navigation: `nav_groups` in `build.py`. A new section also needs its path in `PAGE` in `functions/_count.js`.
- `/api/v1/openapi.json` and `/.well-known/api-catalog` are generated from the endpoint list in `index.json`.
- `.cache/og/` - rendered OG PNGs keyed by SVG hash; ignored by git. OG images need `rsvg-convert` (`brew install librsvg`); without it pages fall back to a summary card.

## Update and build

```sh
python3 -m venv .venv && .venv/bin/pip install segno   # QR codes; the build works without it
python3 scripts/export_model_eval.py path/to/model-eval-v2-full-2026-12-04.sqlite
python3 scripts/export_bbeh.py       # aggregate BBEH search/effort results
python3 scripts/snapshot_prices.py   # OpenRouter prices for the overall index
python3 scripts/refresh_scores.py    # third-party scores for the overall index
python3 scripts/refresh_decisions.py # decision models: benchmarks, prices and picks
node scripts/export_modelfit.mjs     # roles, providers and subscriptions from modelfit
node scripts/auto_refresh.mjs --dry-run   # what the daily refresh would publish (clean checkout only)
.venv/bin/python build.py
python3 -m http.server 8765 --directory public
```

## Deploy (Cloudflare Pages, direct upload)

```sh
wrangler pages project create llm-benches --production-branch main
wrangler d1 migrations apply llm-benches --remote
wrangler pages deploy public --project-name llm-benches --branch main
```

Run the deploy from the repository root: `wrangler.toml` binds the D1 database `llm-benches` as `DB`, and `functions/` holds the counters below. Then add the custom domain `bench.getjump.me` in the Pages project (Custom domains). The zone is on Cloudflare, so the CNAME is created automatically.

## API

| Endpoint | Content |
|---|---|
| `/api/v1/index.json` | benchmarks and endpoints |
| `/api/v1/recommend.json` | picks per run and role, selection rules, omp and opencode presets |
| `/api/v1/pareto.json` | cost vs F1 frontier per run |
| `/api/v1/models.json` | one flat row per run and model |
| `/api/v1/models.csv` | the same rows as CSV |
| `/api/v1/presets/omp-model-roles.yml` | `modelRoles` block for omp |
| `/api/v1/presets/opencode.json` | opencode config with `model` and the plan agent |
| `/api/v1/benchmarks/<id>.json` | full aggregate data |
| `/api/v1/benchmarks/<id>/models.json`, `models.csv`, `pareto.json`, `recommend.json`, `pairs.json` | per-benchmark rows, CSV, frontier, picks and pairwise tests; the global endpoints above stay on the first benchmark for compatibility |
| `/api/v1/benchmarks/<id>/presets/omp-model-roles.yml`, `presets/opencode.json` | per-benchmark presets |
| `/archive/<id>@<version>.json` | the same data frozen at publication, listed with sha256 under `versions` in `index.json` |
| `/api/v1/pairs.json` | pairwise F1 tests for every pair of complete models in a run |
| `/api/v1/models/<id>.json` | one model: every run, rank and head-to-head verdicts |
| `/api/v1/badges/<id>.json` | shields.io endpoint badge; static SVG at `/badges/<id>.svg` |
| `/api/v1/overall.json` | cross-benchmark index: per-family percentiles, overall/coding/general indexes, OpenRouter price, Pareto frontier per index; page at `/overall/` |
| `/api/v1/overall.csv` | one row per model with indexes, price and every family value, version and percentile |
| `/api/v1/presets/roles.json` | model roles for coding agents from the overall index: ranked candidates per ranking (`coding`, `reasoning`, `coding_value`, `reasoning_value`, `cheap`) and profiles (`quality`, `value`) mapping omp roles to rankings. `coding_value`, `reasoning_value` and `cheap` sort by `value_price_usd`: list price and the actual bill per solved Terminal-Bench 4.1 task (`usd_per_solved`) count equally |
| `/api/v1/fit.json` | model roles, picks and Pareto sets from the modelfit catalog, plus intelligence vs cost per task points and frontiers; page at `/roles/` |
| `/api/v1/subscriptions.json` | AI coding subscription value ranking: included credits and allowances valued at provider list and cheapest direct API prices, break-even usage and direct price comparison; page at `/subscriptions/` |
| `/api/v1/decisions.json` | decision models: JevBench and Decision Index scores, price per 1,000 decisions, Pareto lines, picks per task and price limit; page at `/decisions/` |
| `/api/v1/decisions.csv` | the same models, one row per model, with the model id on each gateway |
| `/api/v1/presets/decisions.json` | ready picks of decision models: per task (with 5 candidates), per need (`start`, `lowest_price`, `latency`, `calibration`, `audio`) and per price limit; `refs` has the id to send to Vercel AI Gateway, OpenRouter or OpenCode Go |
| `/api/v1/providers.json` | role picks and Pareto sets for every provider with live credits, quotas, promos and effective prices |
| `/api/v1/providers/<provider>.json` | one provider: models, roles, picks, Pareto sets, plan and usage |

Runs inside one benchmark used different harness revisions: compare models within a run only.

## Presets client

```sh
curl -fsSLO https://bench.getjump.me/cli/llm-benches.mjs
node llm-benches.mjs show                       # roles, picks and two alternatives each
node llm-benches.mjs diff  --agent omp          # what would change in ~/.omp/agent/config.yml
node llm-benches.mjs apply --agent opencode --profile value --yes
node llm-benches.mjs check --agent omp          # exit 1 when the config lags the recommendations
```

- Roles: `default`, `impl`, `smol`, `slow`, `plan`. omp: `modelRoles` (or `modelPresets.<name>.modelRoles` with `--preset`); other roles (`judge`, `web`, `memory`, ...) and `retry.fallbackChains` are not touched. opencode: `model`, `agents.plan.model` (inserted when missing), and `agents.build.model`, `agents.title.model`, `small_model` when they already exist; the deprecated `agent` key is used when the file has it.
- Edits are in place: only the model string changes, effort suffixes (`:high`, `#high`), comments, quotes and formatting stay; a second parse checks the result before anything is written; a backup `<file>.bak.llm-benches.<timestamp>` comes first; `apply` without `--yes` is a dry run.
- Refs are `openrouter/<slug>`, so the agent needs an OpenRouter provider; the client warns when a key moves from another provider. `--exclude google,openai` skips vendors, ids or slug prefixes and falls through to the next candidate.
- The client sends `User-Agent: llm-benches-cli/<version>` and nothing else about you or your config.
- The roles document is cached in `~/.cache/llm-benches/roles.json`; `--offline` uses the cache, `--roles` takes another URL or file. A newer `schema` than the client knows is refused.

## Analytics

No cookies. Two counters run in parallel:

- PostHog (EU cloud, Frankfurt) for page views, page exits, outbound clicks, run tabs, table sorts, copy buttons and the budget picker (`src/app.js`). The library is served from this site (`src/posthog-1.457.11.js`, posthog-js slim build) and loads only on bench.getjump.me. Events go through my proxy at e.getjump.me (a Cloudflare Worker), which drops bots and adds the country. PostHog runs in cookieless mode: nothing is stored in the browser, and unique visitors are a hash of IP, User-Agent and domain with a salt that changes every day; PostHog discards the IP and the User-Agent after hashing.
- Pages Functions in `functions/` write to D1:
  - `/api/*` and `/cli/*`: one counter per day, path and client class (`cli/<version>`, `script`, `browser`, `bot`, `camo`, `empty`), from the User-Agent of successful GET requests. No IP, no full User-Agent.
  - Page views: `app.js` posts the path and the referrer host to `/e`. Stored: time, path, referrer host, country, whether the view started a visit, and a visitor id that is a SHA-256 of a salt, the IP and the User-Agent; the salt changes every UTC day and old salts are deleted, so ids cannot be linked across days. Bots, scripts and cross-site posts are dropped.
  - Daily caps (20,000 writes per kind) keep a flood inside the D1 free tier.

`scripts/metrics.py` prints visits, referrers, pages, API and CLI calls by client, GitHub stars, views, clones and referrers for the last 7 days (`--days N`, `--json`, `--local` for `wrangler pages dev`). GitHub keeps traffic for 14 days only, so the script merges each run into `.metrics/github-traffic.json` (not committed); run it at least every two weeks. Set `WRANGLER` if `wrangler` is not on the PATH.

## Statistics

- Recall and false-alarm rate: Wilson 95% intervals.
- F1: bootstrap 95% interval, 4000 resamples of positive and control cases separately, fixed seed per run and model; none when no fix was accepted.
- Tie with the best: the same bootstrap on the F1 difference to the run leader; tied when its 2.5th percentile is at or below zero. `top_tier` is the cheapest of the leader and its ties.
- Verdict only: confirmed plus unconfirmed claims count as hits, the way a detection-only benchmark would score.
- Head to head: for every pair of complete models in a run, the 2.5th and 97.5th percentiles of the per-draw F1 difference; `ahead`/`behind` when the interval excludes zero, `tie` otherwise. Each model's draws are independent, so the test is conservative compared with a paired one.
- Budget picker (home page, client side): best F1 among complete models under the budget per 1,000 tasks and the false-alarm cap (optionally the upper end of its Wilson interval), then the cheapest model in a `tie` with it.
- Seed agreement: share of class and kind pairs with the same outcome on seed 0 and seed 1 (main run only).
- Overall index: within each family and version (one published table), midrank percentile among the models listed (`MIN_GROUP` = 5 models per version); one row per model and version, the best score when a table has several agents or reasoning settings; vendor-reported numbers are not used; each model uses the first usable version in the family's `versions` order (official board first, then independent evaluators, newest first); the index is the mean percentile over at least `MIN_FAMILIES` = 2 families. When a model `replaces` an older one and scores at least as high in every table they share, the families it lacks are filled with the older model's result (`carried_from`), except secfix (`NEVER_CARRIED`), which needs a run of the model itself; if it also does not cost more (actual bill per solved task, or list price without a bill), the older model gets `replaced_by` and leaves the charts, the frontier and the presets. secfix enters as the F1 percentile in the model's first run with at least 5 complete models. Price is `input + 3 x output` in USD per million tokens. No interval: percentiles move when models are added.
- Coding picks (home page, `coding`, `coding_value` and `cheap` in `presets/roles.json`): Terminal-Bench 4.1 solve rate and cost per solved task from `picks.json`, not the coding index. `coding_value` is the cheapest model tied with the best; `cheap` is the cheapest that solves at least half as many tasks.

## License

Code (`build.py`, `scripts/`, `src/`) is MIT, see `LICENSE`. Benchmark data (`data/`, the published `/api/v1/*` and `/archive/*` files) is CC BY 4.0, except third-party numbers in `data/external/` and in the overall index: they stay under their publishers' terms, each with its source link. The AA Intelligence Index and AA cost data come from [Artificial Analysis](https://artificialanalysis.ai/) through the modelfit catalog. They are used on `/roles/` and in `/api/v1/fit.json` (`data/fit.json`, `data/fit-previous.json`), stay under the terms of Artificial Analysis and are not CC BY 4.0. The overall index does not use them.
