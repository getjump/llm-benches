#!/usr/bin/env node
// Export the modelfit catalog and role profile into data/fit.json for the site.
// Requires a local modelfit checkout (MODELFIT_DIR, or ../modelfit, or ~/Own/modelfit).
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const { preferAA, previousAA, carryForwardAA, carriedAsOf } = await import(
  pathToFileURL(path.join(ROOT, "scripts", "fit_lib.mjs")).href
);

function flag(name) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : null;
}

function firstExisting(candidates) {
  return candidates.find((p) => p && fs.existsSync(p)) ?? null;
}

const MODELFIT_DIR =
  process.env.MODELFIT_DIR ??
  firstExisting([
    path.resolve(ROOT, "..", "modelfit"),
    path.join(os.homedir(), "Own", "modelfit"),
  ]);
if (!MODELFIT_DIR) {
  console.error("export_modelfit: modelfit checkout not found; set MODELFIT_DIR");
  process.exit(2);
}
const CATALOG = flag("catalog") ?? process.env.MODELFIT_CATALOG ?? path.join(os.homedir(), ".cache", "modelfit", "catalog.json");
const PROFILE =
  flag("profile") ??
  process.env.MODELFIT_PROFILE ??
  firstExisting([
    path.join(ROOT, "data", "fit-profile.json"),
    path.join(os.homedir(), ".config", "modelfit", "profiles", "openrouter-parreto.json"),
  ]);
if (!PROFILE) {
  console.error("export_modelfit: profile not found; pass --profile or set MODELFIT_PROFILE");
  process.exit(2);
}
const CONFIG = flag("config") ?? process.env.MODELFIT_CONFIG ?? path.join(os.homedir(), ".config", "modelfit", "config.json");
const CALIBRATION_FILE =
  flag("calibration") ??
  process.env.MODELFIT_CALIBRATION ??
  firstExisting([path.join(ROOT, "data", "fit-calibration.json")]);
const OUT = flag("out") ?? path.join(ROOT, "data", "fit.json");
const PROVIDERS_OUT = flag("providers-out") ?? path.join(ROOT, "data", "providers.json");
const SUBSCRIPTIONS_OUT = flag("subscriptions-out") ?? path.join(ROOT, "data", "subscriptions.json");
const PREVIOUS = flag("previous") ?? path.join(ROOT, "data", "fit.json");
const previousFit = fs.existsSync(PREVIOUS) ? JSON.parse(fs.readFileSync(PREVIOUS, "utf8")) : null;

const { loadProfile, DEFAULT_ROLE_ORDER, resolveTokenMix, blendedPrice, bucketForRole, bucketFallback } = await import(
  pathToFileURL(path.join(MODELFIT_DIR, "src", "profile.js")).href
);
const { pick, filterModels, scoreModel, buildNorm, selectorFor } = await import(
  pathToFileURL(path.join(MODELFIT_DIR, "src", "search.js")).href
);
const { collectProviders, PROVIDER_TOKEN_MIX } = await import(
  pathToFileURL(path.join(MODELFIT_DIR, "src", "provider-economics.js")).href
);

const catalog = JSON.parse(fs.readFileSync(CATALOG, "utf8"));
const profile = loadProfile(PROFILE);
const config = fs.existsSync(CONFIG) ? JSON.parse(fs.readFileSync(CONFIG, "utf8")) : {};
let calibration = config.calibration ?? null;
if (CALIBRATION_FILE && fs.existsSync(CALIBRATION_FILE)) {
  const saved = JSON.parse(fs.readFileSync(CALIBRATION_FILE, "utf8"));
  calibration = saved?.calibration ?? saved;
}
const providers = Array.isArray(config.providers) ? config.providers : ["openrouter"];

// Public comparison uses list-price (non-free) variants: free variants are rate-limited
// and would turn cost per task into zero, which cannot be ranked on a cost axis.
for (const spec of Object.values(profile.roles)) {
  spec.require = { ...(spec.require ?? {}), allow_free: false };
}

// Fixed reference plans instead of the live account, so balances, quota state and
// the current plan cannot reach the public files or change which models are priced.
const REFERENCE_PLANS = { "opencode-go": "go", commandcode: "goat", zai: "lite" };
const collected = await collectProviders({
  env: process.env,
  catalog,
  usage: { reports: Object.entries(REFERENCE_PLANS).map(([provider, planType]) => ({ provider, metadata: { planType } })) },
  plans: {},
  tokenMix: PROVIDER_TOKEN_MIX,
  now: new Date(),
  generate: true,
});

// The OpenRouter provider picks price models by their cheapest active endpoint.
// Apply the same endpoint prices to the role charts so the page matches the
// provider Pareto presets.
const endpointPrices = new Map();
for (const entry of collected.providers?.openrouter?.models ?? []) {
  if (!entry?.canonical || !entry.price) continue;
  if (/:free$/i.test(entry.selector ?? entry.id ?? "")) continue;
  const endpoint = entry.endpoint && typeof entry.endpoint === "object" ? entry.endpoint : null;
  const existing = endpointPrices.get(entry.canonical);
  if (!existing || (endpoint && !existing.endpoint)) {
    endpointPrices.set(entry.canonical, { price: entry.price, endpoint });
  }
}
const { models: carriedModels, carried: carriedAA } = carryForwardAA(catalog.models, previousAA(previousFit));
const fitCatalog = {
  ...catalog,
  models: carriedModels.map((model) => {
    const priced = endpointPrices.get(model.id);
    if (!priced) return model;
    const price = {
      in: priced.price.in,
      out: priced.price.out,
      cache_read: priced.price.cache_read ?? priced.price.in,
      cache_write: priced.price.cache_write ?? priced.price.in,
    };
    return {
      ...model,
      price,
      endpoint: priced.endpoint,
      endpoint_provider: priced.endpoint?.provider ?? null,
    };
  }),
};

const norm = buildNorm(fitCatalog);
const ctxBase = { calibration, providers, profile, norm };
const picks = pick(fitCatalog, profile, ctxBase);
const ctxGlobal = {
  ...ctxBase,
  role: "default",
  token_mix: resolveTokenMix({ profile, role: "default", calibration }),
};

const ROLES = {
  default: { description: "main conversation", omp: "default", opencode: "model" },
  impl: { description: "writes code", omp: "impl", opencode: "agents.build.model" },
  smol: { description: "cheap extraction and scaffolding", omp: "smol", opencode: "small_model" },
  slow: { description: "long reasoning", omp: "slow", opencode: null },
  plan: { description: "planning", omp: "plan", opencode: "agents.plan.model" },
  advisor: { description: "second opinion and review", omp: "advisor", opencode: null },
  task: { description: "subagent task work", omp: "task", opencode: null },
  memory: { description: "memory lookup and compaction", omp: "memory", opencode: null },
};

function round(value, digits = 6) {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const f = 10 ** digits;
  return Math.round(value * f) / f;
}

function valueAt(model, axis, effort) {
  const values = model.axes?.[axis];
  if (!Array.isArray(values) || values.length === 0) return undefined;
  const neutral = values.find((v) => v.effort === null || v.effort === undefined);
  if (effort === null || effort === undefined) return neutral;
  return values.find((v) => v.effort === effort) ?? neutral;
}

function resolveTaskCost(model, effort, ctx) {
  const mix = ctx.token_mix;
  let price;
  try {
    price = blendedPrice(model, mix);
  } catch {
    return null;
  }
  const tc = Array.isArray(model.task_cost) ? model.task_cost : [];
  const measured = (x) => ({ usd: x.usd, source: x.carried ? "aa_carried" : "aa", as_of: x.carried ? x.as_of : null });
  const exact = tc.find((x) => (x.effort ?? null) === (effort ?? null) && Number.isFinite(x.usd));
  if (exact) return measured(exact);
  const neutral = tc.find((x) => (x.effort ?? null) === null && Number.isFinite(x.usd));
  if (neutral) return measured(neutral);
  if (tc.length) {
    const cheapest = tc.filter((x) => Number.isFinite(x.usd)).sort((a, b) => a.usd - b.usd)[0];
    if (cheapest) return measured(cheapest);
  }
  const tt = Array.isArray(model.task_tokens) ? model.task_tokens : [];
  const tExact = tt.find((x) => (x.effort ?? null) === (effort ?? null) && Number.isFinite(x.tokens) && x.tokens > 0);
  const tNeutral = tt.find((x) => (x.effort ?? null) === null && Number.isFinite(x.tokens) && x.tokens > 0);
  const tokens = tExact ?? tNeutral;
  if (tokens) return { usd: (tokens.tokens * price) / 1e6, source: "tokens" };
  for (const bucket of bucketFallback(ctx.role ?? null)) {
    const p50 = calibration?.roles?.[bucket]?.tokens_per_task?.p50;
    if (Number.isFinite(p50) && p50 > 0) return { usd: (p50 * price) / 1e6, source: "calibration" };
  }
  return { usd: (1_000_000 * price) / 1e6, source: "default" };
}

function frontierIds(points, xKey, yKey) {
  const pts = points
    .filter((p) => Number.isFinite(p[xKey]) && p[xKey] > 0 && Number.isFinite(p[yKey]))
    .sort((a, b) => a[xKey] - b[xKey] || b[yKey] - a[yKey] || a.id.localeCompare(b.id));
  const out = [];
  let best = -Infinity;
  for (const p of pts) {
    if (p[yKey] > best + 1e-9) {
      out.push(p.id);
      best = p[yKey];
    }
  }
  return out;
}

function globalPoint(model) {
  const vals = preferAA(model.axes?.["aa.intelligence"]);
  if (vals.length === 0) return null;
  const at = (e) => vals.find((v) => (v.effort ?? null) === (e ?? null)) ?? vals.find((v) => (v.effort ?? null) === null);
  const tc = Array.isArray(model.task_cost) ? model.task_cost : [];
  let efforts;
  if (tc.length > 0) {
    efforts = [...new Set(tc.map((x) => x.effort ?? null))].filter((e) => at(e));
  } else {
    efforts = [...new Set(vals.map((v) => v.effort ?? null))];
  }
  if (efforts.length === 0) return null;
  let bestEffort = efforts[0];
  let bestVal = -Infinity;
  for (const e of efforts) {
    const v = at(e);
    if (v && v.v > bestVal + 1e-9) {
      bestVal = v.v;
      bestEffort = e;
    }
  }
  const cost = resolveTaskCost(model, bestEffort, ctxGlobal);
  if (!cost || !(cost.usd > 0)) return null;
  let price = null;
  try {
    price = blendedPrice(model, ctxGlobal.token_mix);
  } catch {
    price = null;
  }
  const base = `openrouter/${model.id}`;
  return {
    id: model.id,
    name: model.name ?? model.id,
    vendor: model.vendor ?? null,
    intelligence: round(bestVal, 4),
    cost_per_task_usd: round(cost.usd, 6),
    cost_source: cost.source,
    aa_as_of: cost.as_of ?? undefined,
    effort: bestEffort,
    price_blended_usd: round(price, 6),
    endpoint_provider: model.endpoint_provider ?? null,
    selector: bestEffort ? `${base}:${bestEffort}` : base,
  };
}

function compactCandidate(scored, model, roleCtx) {
  let selector = null;
  try {
    selector = selectorFor(model, roleCtx.spec, roleCtx, scored);
  } catch {
    selector = null;
  }
  const iv = valueAt(model, "aa.intelligence", scored.effort);
  const carriedOn = scored.task_cost_source === "aa" ? carriedAsOf(model) : null;
  return {
    id: model.id,
    name: model.name ?? model.id,
    vendor: model.vendor ?? null,
    score: round(scored.score, 4),
    lo: round(scored.lo, 4),
    hi: round(scored.hi, 4),
    task_cost_usd: round(scored.task_cost_usd, 6),
    task_cost_source: carriedOn ? "aa_carried" : scored.task_cost_source ?? null,
    aa_as_of: carriedOn ?? undefined,
    price_blended_usd: round(scored.price, 6),
    endpoint_provider: model.endpoint_provider ?? null,
    effort: scored.effort ?? null,
    free: scored.free === true,
    intelligence: iv ? round(iv.v, 4) : null,
    selector,
    missing: scored.missing ?? [],
  };
}

const declared = Object.keys(profile.roles);
const roleOrder = [
  ...DEFAULT_ROLE_ORDER.filter((r) => declared.includes(r)),
  ...declared.filter((r) => !DEFAULT_ROLE_ORDER.includes(r)),
];

const roles = [];
const pickRoles = new Map();
for (const role of roleOrder) {
  const spec = profile.roles[role];
  const tokenMix = resolveTokenMix({ profile, role, calibration });
  const roleCtx = { ...ctxBase, role, token_mix: tokenMix, spec };
  const eligible = filterModels(fitCatalog, spec.require ?? {}, roleCtx);
  const candidates = [];
  for (const model of eligible) {
    const scored = scoreModel(model, spec, roleCtx);
    if (scored.score === null) continue;
    candidates.push(compactCandidate(scored, model, roleCtx));
  }
  candidates.sort((a, b) => b.score - a.score || a.task_cost_usd - b.task_cost_usd || a.id.localeCompare(b.id));
  const p = picks[role];
  const pickId = p?.canonical ?? null;
  const pickScored = p?.scored ?? null;
  const pickModel = pickId ? fitCatalog.models.find((m) => m.id === pickId) : null;
  const pickIntel = pickModel ? valueAt(pickModel, "aa.intelligence", p?.effort) : undefined;
  const pickRow = pickScored
    ? {
        id: pickId,
        name: pickScored.name ?? pickId,
        vendor: pickScored.vendor ?? null,
        selector: p.selector,
        score: round(pickScored.score, 4),
        lo: round(pickScored.lo, 4),
        hi: round(pickScored.hi, 4),
        effort: pickScored.effort ?? null,
        price_blended_usd: round(pickScored.price, 6),
        endpoint_provider: pickModel?.endpoint_provider ?? null,
        task_cost_usd: round(pickScored.task_cost_usd, 6),
        task_cost_source:
          pickScored.task_cost_source === "aa" && carriedAsOf(pickModel) ? "aa_carried" : pickScored.task_cost_source ?? null,
        aa_as_of: pickScored.task_cost_source === "aa" ? carriedAsOf(pickModel) ?? undefined : undefined,
        intelligence: pickIntel ? round(pickIntel.v, 4) : null,
        free: pickScored.free === true,
      }
    : null;
  if (pickId) {
    if (!pickRoles.has(pickId)) pickRoles.set(pickId, []);
    pickRoles.get(pickId).push(role);
  }
  const pareto = frontierIds(candidates, "task_cost_usd", "score");
  const chartPoints = candidates
    .filter((c) => c.intelligence !== null && c.task_cost_usd > 0)
    .map((c) => ({
      id: c.id,
      name: c.name,
      vendor: c.vendor,
      intelligence: c.intelligence,
      cost_per_task_usd: c.task_cost_usd,
      cost_source: c.task_cost_source,
      aa_as_of: c.aa_as_of,
      effort: c.effort,
      price_blended_usd: c.price_blended_usd,
      score: c.score,
      selector: c.selector,
      is_pick: c.id === pickId,
    }));
  const chartFrontier = frontierIds(chartPoints, "cost_per_task_usd", "intelligence");
  const meta = ROLES[role] ?? { description: "", omp: role, opencode: null };
  roles.push({
    name: role,
    description: meta.description,
    mapping: { omp: meta.omp, opencode: meta.opencode },
    axes: spec.axes ?? {},
    require: spec.require ?? {},
    min_axes: spec.min_axes ?? {},
    effort: spec.effort ?? null,
    select: spec.select ?? null,
    bucket: bucketForRole(role),
    token_mix: tokenMix,
    pick: pickRow ? { ...pickRow, on_pareto: pareto.includes(pickId) } : null,
    pareto,
    candidates,
    chart: { points: chartPoints, frontier: chartFrontier },
  });
}

const globalPoints = fitCatalog.models
  .map(globalPoint)
  .filter(Boolean)
  .map((p) => ({ ...p, roles_pick: pickRoles.get(p.id) ?? [] }))
  .sort((a, b) => a.cost_per_task_usd - b.cost_per_task_usd || b.intelligence - a.intelligence || a.id.localeCompare(b.id));
const globalFrontier = frontierIds(globalPoints, "cost_per_task_usd", "intelligence");

function aaIndexVersion() {
  const dir = path.dirname(CATALOG);
  const file = fs.existsSync(dir) ? fs.readdirSync(dir).find((f) => /^aa_leaderboard-.*\.cache$/.test(f)) : null;
  if (!file) return null;
  return fs.readFileSync(path.join(dir, file), "utf8").match(/Artificial Analysis Intelligence Index v(\d+(?:\.\d+)*)/)?.[1] ?? null;
}

const sources = Object.entries(catalog.sources ?? {}).map(([name, s]) => ({
  name,
  ok: s.ok === true,
  rows: s.rows ?? 0,
  fetched_at: s.fetched_at ?? null,
  stale: s.stale === true,
  skipped: s.skipped === true,
  skipped_reason: s.skipped_reason ?? null,
  error: s.error ?? null,
  layer: s.layer ?? null,
  drift: s.drift === true,
}));

const calibrationSummary = {};
for (const [bucket, data] of Object.entries(calibration?.roles ?? {})) {
  calibrationSummary[bucket] = {
    tokens_per_task: data.tokens_per_task ?? null,
    turns_per_task: data.turns_per_task ?? null,
    cost_per_task_usd: data.cost_per_task_usd ?? null,
    token_mix: data.token_mix ?? null,
    sessions: data.sessions ?? null,
    tasks: data.tasks ?? null,
  };
}

function uncensoredSection(collectedProviders, catalog) {
  const venice = collectedProviders?.venice;
  const roles = venice?.roles ?? {};
  const pickRoles = new Map();
  const paretoRoles = new Map();
  const bestScores = new Map();
  for (const [role, entry] of Object.entries(roles)) {
    const pickId = entry?.pick?.canonical;
    if (pickId) {
      if (!pickRoles.has(pickId)) pickRoles.set(pickId, []);
      pickRoles.get(pickId).push(role);
    }
    for (const item of entry?.pareto ?? []) {
      if (!item?.id) continue;
      if (!paretoRoles.has(item.id)) paretoRoles.set(item.id, []);
      paretoRoles.get(item.id).push(role);
      if (Number.isFinite(item.score)) {
        const current = bestScores.get(item.id);
        if (!current || item.score > current.score) bestScores.set(item.id, { score: item.score, role });
      }
    }
  }
  const models = [];
  const seen = new Set();
  for (const m of venice?.models ?? []) {
    if (!/uncensored|abliterated/i.test(`${m.id} ${m.name ?? ""} ${m.model ?? ""}`)) continue;
    if (seen.has(m.id)) continue;
    seen.add(m.id);
    const best = bestScores.get(m.id) ?? null;
    models.push({
      id: m.id,
      selector: m.selector,
      name: m.name ?? m.id,
      provider: "venice",
      base_model: m.canonical ?? null,
      context: m.context ?? null,
      max_output: m.max_output ?? null,
      reasoning: m.reasoning === true,
      price: m.price ?? null,
      price_blended_usd: round(m.price_blended, 6),
      unit: m.unit ?? "usd_per_m",
      best_score: best ? round(best.score, 4) : null,
      best_role: best ? best.role : null,
      picks_roles: pickRoles.get(m.id) ?? [],
      pareto_roles: paretoRoles.get(m.id) ?? [],
    });
  }
  for (const m of catalog.models) {
    if (!/uncensored|abliterated/i.test(`${m.id} ${m.name ?? ""}`)) continue;
    if (seen.has(m.id)) continue;
    seen.add(m.id);
    let blended = null;
    try {
      blended = round(blendedPrice(m, { uncached: 0.045, cache_read: 0.95, cache_write: 0.001, output: 0.004 }), 6);
    } catch {
      blended = null;
    }
    models.push({
      id: m.id,
      selector: `openrouter/${m.id}`,
      name: m.name ?? m.id,
      provider: "openrouter",
      base_model: m.id,
      context: m.spec?.context ?? null,
      max_output: m.spec?.max_output ?? null,
      reasoning: m.spec?.reasoning === true || m.reasoning === true,
      price: m.price ?? null,
      price_blended_usd: blended,
      unit: "usd_per_m",
      best_score: null,
      best_role: null,
      picks_roles: [],
      pareto_roles: [],
      note: "no benchmark axes in the modelfit catalog; not scored",
    });
  }
  models.sort(
    (a, b) =>
      (b.best_score ?? -1) - (a.best_score ?? -1) ||
      (a.price_blended_usd ?? Infinity) - (b.price_blended_usd ?? Infinity) ||
      a.id.localeCompare(b.id),
  );
  const roleOrder = ["default", "impl", "smol", "slow", "plan", "advisor", "task", "memory"];
  const orderedRoles = {};
  for (const role of roleOrder) {
    if (roles[role]) orderedRoles[role] = roles[role];
  }
  for (const [role, entry] of Object.entries(roles)) {
    if (!orderedRoles[role]) orderedRoles[role] = entry;
  }
  return {
    scope:
      "This section lists uncensored and abliterated models separately from the standard OpenRouter role picks. Prices for Venice AI variants come from the Venice API. Each variant is scored against the benchmark axes of its base model.",
    models,
    roles: orderedRoles,
    notes: venice?.notes ?? [],
    provider_api: "/api/v1/providers/venice.json",
  };
}

const uncensored = uncensoredSection(collected.providers, catalog);

// Public provider data keeps list prices, allowances and model economics; live
// account state (balances, quota usage, current plan, local config presence)
// stays out of the committed JSON and the public API.
function publicProvider(entry) {
  const { usage, limits_summary, plan, present_in, ...rest } = entry;
  return {
    ...rest,
    sources: (entry.sources ?? []).map(({ auth, ...source }) => source),
  };
}
const publicProviders = Object.fromEntries(
  Object.entries(collected.providers ?? {}).map(([id, entry]) => [id, publicProvider(entry)]),
);

const doc = {
  schema: 1,
  generated_at: new Date().toISOString(),
  catalog_generated_at: catalog.generated_at ?? null,
  catalog_models: catalog.models.length,
  aa_index_version: aaIndexVersion(),
  profile: profile.name ?? null,
  profile_token_mix: profile.token_mix ?? null,
  calibration: {
    updated_at: calibration?.updated_at ?? null,
    window_days: calibration?.window_days ?? null,
    sources: calibration?.sources ?? [],
    roles: calibrationSummary,
  },
  sources,
  attribution: [
    { name: "Artificial Analysis", url: "https://artificialanalysis.ai/", note: "Intelligence Index, capability indices, measured cost per task and tokens per task. Attribution required." },
    { name: "OpenRouter", url: "https://openrouter.ai/", note: "Model ids, list prices, context and specs, speed stats, and the benchmark block." },
    { name: "LiveBench 2.0", url: "https://livebench.ai/", note: "Coding, reasoning and other LiveBench categories." },
    { name: "Vals AI", url: "https://vals.ai/", note: "Vals index and vibe-code scores, CC BY 4.0. Attribution required." },
    { name: "Terminal-Bench 4.1", url: "https://www.tbench.ai/", note: "Terminal-Bench accuracy and interval." },
    { name: "models.dev", url: "https://models.dev/", note: "Release dates, context limits and knowledge cutoffs." },
    { name: "bench.getjump.me", url: "https://bench.getjump.me/", note: "secfix F1 and false-alarm rate." },
    { name: "Venice AI", url: "https://venice.ai/", note: "Uncensored and abliterated model variants and API list prices." },
  ],
  method: {
    roles: "Role names are the omp and opencode role names. The profile is openrouter-parreto from modelfit. Free variants are disabled. Every cost per task is therefore positive and comparable.",
    score: "The score is a weighted mean of percentile-normalized axes, computed after hard requirements are applied. A missing axis is shrunk toward 50 when its source has enough models. Scores run from 0 to 100 and are relative to the catalog.",
    pick: "The modelfit pick uses two rules. With select=value, the pick is the model with the cheapest blended price among models within 3 score points of the best score. With select=best, the pick is the model with the highest score. Blended price uses the profile token mix: 4.5% uncached input, 95% cache read, 0.1% cache write and 0.4% output.",
    endpoint_pricing: "OpenRouter prices use the cheapest active endpoint that meets the role context and output limits and the omp OpenRouter routing order. The endpoint provider is shown next to each price when available. Models without a qualifying endpoint keep their catalog price.",
    intelligence: "The AA (Artificial Analysis) Intelligence Index at the chosen effort, on a 0 to 100 scale. The all-models chart uses, for each model, the effort with the highest measured intelligence among efforts that have a measured task cost. A role chart uses the effort that modelfit selects for that role.",
    carried_aa: "Artificial Analysis drops older models from its leaderboard when a successor ships. For a model that is still on OpenRouter, the last measured AA Intelligence Index and cost per task from the previous export are kept, marked aa_carried, with the date they were measured in aa_as_of. The all-models chart prefers AA values at a named effort over the rounded index that OpenRouter reports.",
    cost_per_task: "Cost per task is computed in this order. First: AA measured cost per Intelligence Index task at the chosen effort, when available. Second: AA measured tokens per task times the blended list price. Third: calibrated tokens per task (median, from omp and opencode sessions) times the blended list price. Fourth: 1M tokens times the blended list price.",
    role_pareto: "A model is in the role Pareto set when no other eligible model has both a higher role score and a lower cost per task. Models with zero or missing cost are excluded.",
    chart_pareto: "A model is on the intelligence-cost frontier when no other plotted model has both a higher Intelligence Index and a lower cost per task. The log cost axis excludes zero-cost points.",
    calibration: "Tokens per task (median) is calibrated from local omp and opencode session stores. The calibration bucket follows the role: main, subagent, advisor or memory.",
    uncensored: "Venice AI uncensored and abliterated variants are scored against the benchmark axes of their base models and listed separately. Venice role picks use the modelfit venice-parreto profile. That profile includes only variants named uncensored or abliterated. OpenRouter catalog models whose names match uncensored but have no benchmark axes are listed and are not scored. Requirements are relaxed for a role only when no variant meets every requirement.",
  },
  carried_aa: carriedAA,
  roles,
  uncensored,
  chart: {
    points: globalPoints,
    frontier: globalFrontier,
  },
};

fs.mkdirSync(path.dirname(OUT), { recursive: true });
fs.writeFileSync(OUT, JSON.stringify(doc, null, 2) + "\n");
for (const c of carriedAA) {
  console.log(`kept last AA data for ${c.id} from ${c.as_of} (${[c.intelligence && "intelligence", c.cost && "cost per task"].filter(Boolean).join(", ")})`);
}
console.log(
  `wrote ${path.relative(ROOT, OUT)}: ${roles.length} roles, ${globalPoints.length} chart points, ${globalFrontier.length} frontier models, ${doc.catalog_generated_at}`,
);

const providerDoc = {
  schema: 1,
  generated_at: collected.generated_at,
  catalog_generated_at: collected.catalog_generated_at,
  reference_plans: REFERENCE_PLANS,
  token_mix: PROVIDER_TOKEN_MIX,
  scope: "This document gives, for each provider, role picks and Pareto sets. It uses credits, quotas, promos and API prices collected from omp and opencode configurations and from provider sources.",
  method: {
    pricing: "Provider prices are converted to one billing unit per provider. API providers use USD per 1M tokens. OpenCode Go and Command Code use the share of the monthly allowance spent per 1M tokens. Z.ai uses credits per 1M tokens. Time-of-day multipliers and active promos are evaluated at collection time. OpenRouter models use the cheapest active endpoint allowed by the omp routing order.",
    profiles: "Each provider uses the same role profiles as modelfit: default, smol, task, impl, memory, plan, slow and advisor. Price caps are relative to the provider. Requirements are relaxed only when a provider has no eligible model.",
    pareto: "Per provider and role: models that meet the role requirements, scored by modelfit. A model is in the Pareto set when no other eligible model has both a higher score and a lower effective price in that provider's billing unit.",
    pick: "The modelfit pick: with select=value, the cheapest eligible model within the default tolerance of the best score. With select=best, the model with the highest score.",
    units: "allowance_fraction_per_m = share of a model's monthly allowance spent per 1M blended tokens; credits_per_m = Z.ai credits per 1M blended tokens; usd_per_m = USD per 1M blended tokens.",
    account: "Live account state is not exported. The export excludes balances, quota usage, the current plan and whether the provider is configured locally. It publishes public list prices, plan allowances and model economics only. Plan-dependent prices use the reference plans in reference_plans.",
  },
  providers: publicProviders,
};
const leak = JSON.stringify([providerDoc, collected.subscriptions]).match(/credit balance[^"]*|pinned to [^"]*config\.plans|\/Users\/[^"]*/i);
if (leak) {
  console.error(`export_modelfit: account state in public data: ${leak[0]}`);
  process.exit(3);
}
fs.writeFileSync(PROVIDERS_OUT, JSON.stringify(providerDoc, null, 2) + "\n");
fs.writeFileSync(SUBSCRIPTIONS_OUT, JSON.stringify(collected.subscriptions, null, 2) + "\n");
console.log(
  `wrote ${path.relative(ROOT, PROVIDERS_OUT)} and ${path.relative(ROOT, SUBSCRIPTIONS_OUT)}: ${Object.keys(providerDoc.providers).length} providers, ${collected.subscriptions.subscriptions.length} subscription plans`,
);
