// Pure helpers for scripts/export_modelfit.mjs and scripts/auto_refresh.mjs.
//
// carryForwardAA: Artificial Analysis drops older models from its leaderboard when a
// successor ships. The catalog then loses their measured intelligence and cost per task,
// and the export would fall back to an estimate that can be ten times lower. For a model
// still in the catalog, the last measured values from the previous published fit.json
// are put back and marked with the date they were measured.
//
// fitDiff: what changed between two fit.json documents, plus alarms for data that looks
// wrong rather than new.

const effortKey = (e) => e ?? "";

export function preferAA(values) {
  if (!Array.isArray(values)) return [];
  const aa = values.filter((v) => v.src === "aa");
  return aa.length ? aa : values;
}

export function previousAA(prevFit) {
  const out = new Map();
  if (!prevFit) return out;
  const base = prevFit.catalog_generated_at ?? prevFit.generated_at ?? null;
  const add = (id, effort, intelligence, cost, source, asOf) => {
    if (!id || (source !== "aa" && source !== "aa_carried")) return;
    if (!out.has(id)) out.set(id, { as_of: asOf ?? base, cost: new Map(), intelligence: new Map() });
    const m = out.get(id);
    if (asOf && (!m.as_of || asOf < m.as_of)) m.as_of = asOf;
    if (Number.isFinite(cost) && cost > 0) m.cost.set(effortKey(effort), cost);
    if (Number.isFinite(intelligence)) m.intelligence.set(effortKey(effort), intelligence);
  };
  for (const p of prevFit.chart?.points ?? []) {
    add(p.id, p.effort, p.intelligence, p.cost_per_task_usd, p.cost_source, p.aa_as_of);
  }
  for (const r of prevFit.roles ?? []) {
    for (const c of r.candidates ?? []) {
      add(c.id, c.effort, c.intelligence, c.task_cost_usd, c.task_cost_source, c.aa_as_of);
    }
  }
  return out;
}

export function carryForwardAA(models, previous) {
  const carried = [];
  const result = models.map((model) => {
    const prev = previous.get(model.id);
    if (!prev) return model;
    const hasCost = (model.task_cost ?? []).some((x) => Number.isFinite(x.usd));
    const hasIntel = (model.axes?.["aa.intelligence"] ?? []).some((v) => v.src === "aa");
    const needCost = !hasCost && prev.cost.size > 0;
    const needIntel = !hasIntel && prev.intelligence.size > 0;
    if (!needCost && !needIntel) return model;
    const next = { ...model, axes: { ...(model.axes ?? {}) } };
    const unkey = (k) => (k === "" ? null : k);
    if (needCost) {
      next.task_cost = [...prev.cost].map(([e, usd]) => ({ usd, effort: unkey(e), src: "aa", as_of: prev.as_of, carried: true }));
    }
    if (needIntel) {
      next.axes["aa.intelligence"] = [
        ...(model.axes?.["aa.intelligence"] ?? []),
        ...[...prev.intelligence].map(([e, v]) => ({ v, effort: unkey(e), src: "aa", as_of: prev.as_of, carried: true })),
      ];
    }
    carried.push({ id: model.id, name: model.name ?? model.id, as_of: prev.as_of, cost: needCost, intelligence: needIntel });
    return next;
  });
  return { models: result, carried };
}

export function carriedAsOf(model) {
  const hit = (model?.task_cost ?? []).find((x) => x.carried);
  return hit ? hit.as_of : null;
}

const byId = (rows) => new Map((rows ?? []).map((r) => [r.id, r]));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

export function fitDiff(oldFit, newFit, { costRatio = 3, intelligenceDelta = 3 } = {}) {
  const changes = [];
  const alarms = [];
  const op = byId(oldFit.chart?.points);
  const np = byId(newFit.chart?.points);
  const added = [...np.keys()].filter((id) => !op.has(id)).sort();
  const removed = [...op.keys()].filter((id) => !np.has(id)).sort();
  if (added.length) changes.push({ kind: "models_added", ids: added });
  if (removed.length) changes.push({ kind: "models_removed", ids: removed });
  const oldRoles = new Map((oldFit.roles ?? []).map((r) => [r.name, r]));
  for (const r of newFit.roles ?? []) {
    const o = oldRoles.get(r.name);
    if (!o) {
      changes.push({ kind: "role_added", role: r.name });
      continue;
    }
    const before = o.pick ? `${o.pick.id}:${o.pick.effort ?? ""}` : null;
    const after = r.pick ? `${r.pick.id}:${r.pick.effort ?? ""}` : null;
    if (before !== after) changes.push({ kind: "pick", role: r.name, before, after });
    if (!same(o.pareto, r.pareto)) changes.push({ kind: "role_pareto", role: r.name, before: o.pareto, after: r.pareto });
  }
  if (!same(oldFit.chart?.frontier, newFit.chart?.frontier)) {
    changes.push({ kind: "frontier", before: oldFit.chart?.frontier ?? [], after: newFit.chart?.frontier ?? [] });
  }
  for (const [id, n] of np) {
    const o = op.get(id);
    if (!o) continue;
    const measured = (s) => s === "aa" || s === "aa_carried";
    if (measured(o.cost_source) && !measured(n.cost_source)) {
      alarms.push({ kind: "cost_source", id, before: o.cost_source, after: n.cost_source, cost_before: o.cost_per_task_usd, cost_after: n.cost_per_task_usd });
    } else if (o.cost_source === n.cost_source && o.effort === n.effort && o.cost_per_task_usd > 0 && n.cost_per_task_usd > 0) {
      const ratio = n.cost_per_task_usd / o.cost_per_task_usd;
      if (ratio >= costRatio || ratio <= 1 / costRatio) alarms.push({ kind: "cost_jump", id, before: o.cost_per_task_usd, after: n.cost_per_task_usd });
    }
    if (o.effort === n.effort && Math.abs(n.intelligence - o.intelligence) >= intelligenceDelta) {
      alarms.push({ kind: "intelligence_jump", id, before: o.intelligence, after: n.intelligence });
    }
  }
  return {
    catalog_before: oldFit.catalog_generated_at ?? null,
    catalog_after: newFit.catalog_generated_at ?? null,
    changes,
    alarms,
    carried: newFit.carried_aa ?? [],
  };
}

export function formatDiff(diff) {
  const lines = [`catalog ${diff.catalog_before} -> ${diff.catalog_after}`];
  if (!diff.changes.length && !diff.alarms.length) lines.push("no changes in roles, Pareto sets or the chart");
  for (const c of diff.changes) {
    if (c.kind === "models_added" || c.kind === "models_removed") lines.push(`${c.kind.replace("_", " ")}: ${c.ids.join(", ")}`);
    else if (c.kind === "pick") lines.push(`pick ${c.role}: ${c.before} -> ${c.after}`);
    else if (c.kind === "role_pareto") lines.push(`pareto ${c.role}: ${c.before.join(", ")} -> ${c.after.join(", ")}`);
    else if (c.kind === "frontier") lines.push(`chart frontier: ${c.before.join(", ")} -> ${c.after.join(", ")}`);
    else lines.push(`${c.kind}: ${c.role ?? ""}`);
  }
  for (const a of diff.alarms) {
    if (a.kind === "catalog_stale") lines.push(`ALARM the modelfit catalog ${a.id} is ${a.after}; check the refresh job`);
    else if (a.kind === "cost_source") lines.push(`ALARM ${a.id}: cost source ${a.before} -> ${a.after} (${a.cost_before} -> ${a.cost_after} USD per task)`);
    else lines.push(`ALARM ${a.id}: ${a.kind} ${a.before} -> ${a.after}`);
  }
  for (const c of diff.carried) lines.push(`carried AA data for ${c.id} from ${c.as_of}`);
  return lines.join("\n");
}

// scoresDiff: what a refresh of data/external/scores.json changes. LMArena ratings move by a
// point or two with every snapshot; only a model that appears in or leaves LMArena counts.
// Any change in the other tables counts.
export function scoresDiff(oldDoc, newDoc) {
  const best = (doc) => {
    const out = new Map();
    for (const r of doc?.rows ?? []) {
      if (!r.model || typeof r.score !== "number") continue;
      const fam = r.bench === "lmarena-text" ? "lmarena-text" : `${r.bench} ${r.version}`;
      const key = `${fam}\u0000${r.model}`;
      out.set(key, Math.max(out.get(key) ?? -Infinity, r.score));
    }
    return out;
  };
  const a = best(oldDoc);
  const b = best(newDoc);
  const split = (k) => k.split("\u0000");
  const added = [...b.keys()].filter((k) => !a.has(k)).map((k) => ({ family: split(k)[0], model: split(k)[1], score: b.get(k) }));
  const removed = [...a.keys()].filter((k) => !b.has(k)).map((k) => ({ family: split(k)[0], model: split(k)[1], score: a.get(k) }));
  const changed = [...b.keys()]
    .filter((k) => a.has(k) && Math.abs(a.get(k) - b.get(k)) > 0.05)
    .map((k) => ({ family: split(k)[0], model: split(k)[1], before: a.get(k), after: b.get(k) }));
  const significant = added.length > 0 || removed.length > 0 || changed.some((c) => c.family !== "lmarena-text");
  const order = (x, y) => x.family.localeCompare(y.family) || x.model.localeCompare(y.model);
  return { added: added.sort(order), removed: removed.sort(order), changed: changed.sort(order), significant };
}

const listNames = (xs) => (xs.length > 1 ? `${xs.slice(0, -1).join(", ")} and ${xs.at(-1)}` : xs[0] ?? "");

const DECISION_SCALES = { decision_index: "Decision Index", jevbench_e2: "JevBench epoch 2", jevbench_e1: "JevBench epoch 1" };
const DECISION_PRICE_JUMP = 3;
const DECISION_SCORE_JUMP = 3;

// decisionsDiff: what a refresh of data/decisions.json changes. lines go to the changelog,
// alarms hold the new file back until a person has read the report.
export function decisionsDiff(oldDoc, newDoc) {
  const lines = [];
  const alarms = [];
  const a = new Map(oldDoc.models.map((m) => [m.id, m]));
  const b = new Map(newDoc.models.map((m) => [m.id, m]));
  const name = (id) => (b.get(id) ?? a.get(id))?.name ?? id ?? "none";
  const some = (xs) => (xs.length > 5 ? `${xs.slice(0, 5).join("; ")}; and ${xs.length - 5} more` : xs.join("; "));
  const measured = (m) => Object.values(m.scores).some((v) => v !== null);
  const added = [...b.keys()].filter((id) => !a.has(id));
  const removed = [...a.keys()].filter((id) => !b.has(id));
  if (added.length) lines.push(`New decision models: ${some(added.map(name))}.`);
  if (removed.length) lines.push(`Decision models no longer in any catalog: ${some(removed.map(name))}.`);
  for (const id of removed) if (measured(a.get(id))) alarms.push(`${name(id)}: a measured model left every catalog`);
  const prices = [];
  const scores = [];
  for (const [id, m] of b) {
    const old = a.get(id);
    if (!old) continue;
    const before = old.price.usd_per_1k || null;
    const after = m.price.usd_per_1k || null;
    if (before !== after) {
      prices.push(`${m.name}, ${before ? `$${before}` : "no paid price"} to ${after ? `$${after}` : "no paid price"}`);
      if (before && !after) alarms.push(`${m.name}: the paid price disappeared (was $${before} per 1,000 decisions)`);
      else if (before && Math.max(before / after, after / before) >= DECISION_PRICE_JUMP) alarms.push(`${m.name}: price $${before} -> $${after} per 1,000 decisions`);
    }
    for (const [key, label] of Object.entries(DECISION_SCALES)) {
      const x = old.scores[key];
      const y = m.scores[key];
      if (x === y) continue;
      scores.push(`${m.name} in ${label}, ${x ?? "no score"} to ${y ?? "no score"}`);
      if (x !== null && (y === null || Math.abs(y - x) >= DECISION_SCORE_JUMP)) alarms.push(`${m.name}: ${label} ${x} -> ${y ?? "no score"}`);
    }
  }
  if (prices.length) lines.push(`Prices per 1,000 decisions: ${some(prices)}.`);
  if (scores.length) lines.push(`Decision model scores: ${some(scores)}.`);
  const picks = (doc) => new Map([
    ["the model to start with", doc.picks.value],
    ["low latency", doc.picks.latency],
    ["calibration", doc.picks.calibration.e2],
    ["audio", doc.picks.media],
    ...Object.entries(DECISION_SCALES).map(([k, label]) => [`the highest ${label} score`, doc.picks.accuracy[k]]),
    ...doc.budgets.flatMap((l) => Object.entries(DECISION_SCALES).map(([k, label]) => [`up to $${l.max_usd_per_1k} in ${label}`, l.best[k]])),
    ...doc.tasks.map((t) => [`"${t.label}"`, t.pick]),
  ]);
  const was = picks(oldDoc);
  const now = picks(newDoc);
  const moved = [...now].filter(([k, id]) => was.get(k) !== id);
  if (moved.length) lines.push(`Decision picks: ${some(moved.map(([k, id]) => `${k}, now ${name(id)} (was ${name(was.get(k))})`))}.`);
  for (const [k, id] of moved) if (!id) alarms.push(`no pick for ${k} (was ${name(was.get(k))})`);
  const source = (doc) => doc.sources.find((s) => s.id === "decision_index").name;
  if (source(oldDoc) !== source(newDoc)) alarms.push(`new benchmark version: ${source(oldDoc)} -> ${source(newDoc)}`);
  const data = ({ version, sources, ...rest }) => JSON.stringify(rest);
  const significant = alarms.length > 0 || data(oldDoc) !== data(newDoc);
  if (significant && !lines.length) lines.push("Decision models: catalog details, task scores or the list of open models changed.");
  return { lines, alarms, significant };
}

// changelogEntry: the changelog item for one automatic refresh, in plain sentences.
export function changelogEntry(date, { scores = null, overallVersion = null, fit = null, names = new Map(), rankingChanged = false, decisions = null }, takenIds = new Set()) {
  const body = [];
  if (scores?.significant) {
    const byFam = new Map();
    for (const x of scores.added) byFam.set(x.family, [...(byFam.get(x.family) ?? []), x.model]);
    const parts = [...byFam].map(([fam, ms]) => `${listNames(ms)} in ${fam}`);
    body.push(`The overall index is now version ${overallVersion}.` + (parts.length ? ` New results: ${parts.join("; ")}.` : ""));
    const moved = scores.changed.filter((c) => c.family !== "lmarena-text");
    if (moved.length) body.push(`Changed results: ${moved.map((c) => `${c.model} in ${c.family}, ${c.before} to ${c.after}`).join("; ")}.`);
    if (scores.removed.length) body.push(`No longer listed: ${scores.removed.map((c) => `${c.model} in ${c.family}`).join("; ")}.`);
  }
  const name = (id) => names.get(id) ?? id;
  for (const c of fit?.changes ?? []) {
    if (c.kind === "models_added") body.push(`New on the roles chart: ${listNames(c.ids.map(name))}.`);
    else if (c.kind === "models_removed") body.push(`No longer on the roles chart: ${listNames(c.ids.map(name))}.`);
    else if (c.kind === "pick") body.push(`Role ${c.role}: the pick is now ${c.after ? name(c.after.split(":")[0]) : "none"} (was ${c.before ? name(c.before.split(":")[0]) : "none"}).`);
    else if (c.kind === "frontier") body.push(`Intelligence-cost frontier: ${listNames(c.after.map(name))}.`);
  }
  if (rankingChanged) body.push("The subscription value ranking changed.");
  if (decisions && (fit || rankingChanged) && !body.length) body.push("Prices and role data refreshed from the modelfit catalog.");
  body.push(...(decisions?.lines ?? []));
  const onlyDecisions = decisions && !scores?.significant && !fit && !rankingChanged;
  let id = `${date}-auto-refresh`;
  for (let n = 2; takenIds.has(id); n++) id = `${date}-auto-refresh-${n}`;
  return {
    id,
    date,
    title: scores?.significant ? "Data refresh: overall index, roles and prices" : onlyDecisions ? "Data refresh: decision models" : "Data refresh: roles and prices",
    body: body.join(" ") || "Prices and role data refreshed from the modelfit catalog.",
    url: scores?.significant ? "/overall/" : onlyDecisions ? "/decisions/" : "/roles/",
  };
}
