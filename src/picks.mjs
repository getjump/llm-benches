const Z95 = 1.96;

const norm = (s) => String(s ?? "").toLowerCase().replace(/[^a-z0-9.]+/g, " ").trim();

export function tied(a, b) {
  if (a.tied_with) return a.tied_with.includes(b.id);
  if (a.se == null || b.se == null) return null;
  return Math.abs(a.score - b.score) <= Z95 * Math.hypot(a.se, b.se);
}

export function allModels(doc) {
  const out = new Map();
  for (const task of doc.tasks) for (const r of task.rows) if (!out.has(r.id)) out.set(r.id, { id: r.id, model: r.model, vendor: r.vendor, openrouter: r.openrouter });
  return [...out.values()].sort((a, b) => a.model.localeCompare(b.model, "en", { numeric: true }));
}

export function findModel(doc, query) {
  const q = norm(query);
  const models = allModels(doc);
  const keys = (m) => [m.id, m.model, m.openrouter, m.openrouter?.split("/")[1], m.model.replace(/^Claude /, "")].map(norm);
  const exact = q ? models.find((m) => keys(m).includes(q)) : null;
  if (exact) return { model: exact, suggestions: [] };
  const words = q.split(" ").filter(Boolean);
  const near = words.length ? models.filter((m) => words.every((w) => norm(m.model).includes(w))) : [];
  return { model: near.length === 1 ? near[0] : null, suggestions: near.slice(0, 8).map((m) => m.model) };
}

const round = (x, n = 4) => (x == null ? null : Number(x.toFixed(n)));

function brief(r, top) {
  return {
    id: r.id, model: r.model, vendor: r.vendor, openrouter: r.openrouter, score: r.score, cost_usd: r.cost_usd, setup: r.setup,
    ...(top && top !== r ? { points_below_best: round(top.score - r.score) } : {}), source_url: r.source_url,
  };
}

export function pick(doc, { task: taskId, exclude_vendors = [], max_cost_usd = null } = {}) {
  const task = doc.tasks.find((t) => t.id === taskId);
  if (!task) {
    const gap = doc.not_covered.find((t) => t.id === taskId);
    return {
      status: "not_enough_data", task: taskId, reason: gap?.why ?? "This site has no data for this kind of work.", see: gap?.see ?? null,
      covered_tasks: doc.tasks.map((t) => t.id),
    };
  }
  const skip = new Set(exclude_vendors.map(norm));
  const rows = task.rows.filter((r) => !skip.has(norm(r.vendor)) && (max_cost_usd == null || (r.cost_usd != null && r.cost_usd <= max_cost_usd)));
  const about = {
    task: task.id, benchmark: task.benchmark, measure: task.measure, unit: task.unit, cost_meaning: task.cost_label, data_version: doc.version,
    how_ties_are_tested: task.test, caveats: task.caveats,
  };
  if (!rows.length) return { status: "not_enough_data", ...about, reason: "No model in the table meets these limits." };
  const best = rows[0];
  const group = rows.filter((r) => r === best || tied(best, r));
  const cheapest = group.filter((r) => r.cost_usd != null).sort((a, b) => a.cost_usd - b.cost_usd || b.score - a.score)[0] ?? null;
  const cheaper = [];
  let top = -Infinity;
  for (const r of rows.filter((x) => x.cost_usd != null).sort((a, b) => a.cost_usd - b.cost_usd || b.score - a.score)) {
    if (r.score <= top) continue;
    top = r.score;
    if (cheapest && r.cost_usd < cheapest.cost_usd) cheaper.push(brief(r, best));
  }
  return {
    status: group.length > 1 ? "tie" : "clear",
    ...about,
    recommendation: brief(cheapest ?? best, best),
    why: group.length > 1
      ? `${group.length} models are within the error margin of the best score. ${cheapest ? `${cheapest.model} costs the least of them.` : "Costs are not known."}`
      : `${best.model} is ahead of every other model in this table by more than the error margin.`,
    best_score: brief(best, best),
    tied: group.map((r) => brief(r, best)),
    weaker_but_cheaper: cheaper.reverse().slice(0, 4),
  };
}

export function compare(doc, a, b) {
  const shared = [];
  const missing = [];
  for (const task of doc.tasks) {
    const x = task.rows.find((r) => r.id === a);
    const y = task.rows.find((r) => r.id === b);
    if (!x || !y) {
      missing.push({ task: task.id, benchmark: task.benchmark, no_result_for: [!x && a, !y && b].filter(Boolean) });
      continue;
    }
    const same = tied(x, y);
    const margin = x.se != null && y.se != null ? Z95 * Math.hypot(x.se, y.se) : null;
    shared.push({
      task: task.id, name: task.name, benchmark: task.benchmark, measure: task.measure, unit: task.unit, cost_meaning: task.cost_label,
      a: brief(x), b: brief(y), difference: round(x.score - y.score), margin95: round(margin, 2),
      verdict: same == null ? "unknown" : same ? "tie" : x.score > y.score ? "a" : "b",
    });
  }
  return { status: shared.length ? "ok" : "not_enough_data", a, b, data_version: doc.version, shared, missing };
}
