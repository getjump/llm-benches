import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PAGE = join(ROOT, "public", "decisions", "index.html");
const API = join(ROOT, "public", "api", "v1", "decisions.json");
const doc = JSON.parse(readFileSync(join(ROOT, "data", "decisions.json"), "utf8"));
const byId = new Map(doc.models.map((m) => [m.id, m]));
const price = (m) => m.price.usd_per_1k;
const SCALES = ["decision_index", "jevbench_e2", "jevbench_e1"];

test("each Pareto line holds exactly the models that nothing cheaper beats", () => {
  for (const key of SCALES) {
    const rows = doc.models.filter((m) => m.scores[key] !== null && price(m));
    const expected = rows
      .filter((m) => !rows.some((o) => o !== m && price(o) <= price(m) && o.scores[key] >= m.scores[key] && (price(o) < price(m) || o.scores[key] > m.scores[key])))
      .map((m) => m.id)
      .sort();
    assert.deepEqual([...doc.pareto[key]].sort(), expected, key);
  }
});

test("price limits pick the highest score inside the limit", () => {
  for (const b of doc.budgets) {
    for (const key of SCALES) {
      const inside = doc.models.filter((m) => m.scores[key] !== null && price(m) && price(m) <= b.max_usd_per_1k + 1e-9);
      assert.equal(byId.get(b.best[key]).scores[key], Math.max(...inside.map((m) => m.scores[key])), `${key} ${b.max_usd_per_1k}`);
    }
  }
});

test("task picks follow the rule and skip models with a large public gap", () => {
  const { task_near, task_budget, max_public_gap } = doc.thresholds;
  for (const t of doc.tasks) {
    const score = (id) => byId.get(id).decision_index.tasks[t.id];
    assert.ok(price(byId.get(t.low_price)) <= task_budget);
    assert.equal(t.pick, score(t.low_price) >= score(t.best) - task_near ? t.low_price : t.best, t.id);
    for (const id of [t.pick, t.best, t.low_price]) assert.ok(byId.get(id).decision_index.public_gap <= max_public_gap, id);
  }
});

test("a temporary discount does not change the ranking price", () => {
  for (const m of doc.models.filter((m) => m.price.promo_until)) {
    assert.ok(m.price.usd_per_1k > m.price.current_usd_per_1k, m.id);
  }
});

test("links to models that you run yourself go to Hugging Face over https", () => {
  for (const m of doc.open_models) assert.match(m.url, /^https:\/\/huggingface\.co\/[\w.-]+\/[\w.-]+\/?$/);
});

test("a model has a score in one JevBench epoch at most", () => {
  for (const m of doc.models) assert.ok(m.scores.jevbench_e1 === null || m.scores.jevbench_e2 === null, m.id);
});

test("the presets give the picked models with ids that the gateways list", { skip: !existsSync(PAGE) && "run build.py first" }, () => {
  const presets = JSON.parse(readFileSync(join(ROOT, "public", "api", "v1", "presets", "decisions.json"), "utf8"));
  assert.deepEqual(Object.keys(presets.tasks), doc.tasks.map((t) => t.id));
  for (const t of doc.tasks) {
    const p = presets.tasks[t.id];
    assert.equal(p.pick.id, t.pick);
    assert.equal(p.candidates[0].id, t.best);
    for (const c of p.candidates) assert.ok(!t.excluded.includes(c.id), c.id);
  }
  const all = [
    ...Object.values(presets.needs).map((n) => n.pick),
    ...Object.values(presets.tasks).flatMap((t) => [t.pick, ...t.candidates]),
    ...presets.price_limits.flatMap((l) => Object.values(l.best)),
  ];
  for (const m of all) {
    assert.ok(Object.keys(m.refs).length > 0, m.id);
    for (const [gateway, r] of Object.entries(m.refs)) {
      const offers = byId.get(m.id).offers.filter((o) => o.catalog.replace("-", "_") === gateway);
      assert.ok(offers.some((o) => o.id === r.id), r.id);
      assert.equal(r.free, r.usd_per_1k === 0, r.id);
      assert.equal(Boolean(r.usd_per_1k), offers.some((o) => o.usd_per_1k), r.id);
    }
  }
});

test("the CSV has one row per model", { skip: !existsSync(PAGE) && "run build.py first" }, () => {
  const rows = readFileSync(join(ROOT, "public", "api", "v1", "decisions.csv"), "utf8").trim().split("\n");
  assert.equal(rows.length, doc.models.length + 1);
});

test("the page and the API are published", { skip: !existsSync(PAGE) && "run build.py first" }, () => {
  assert.deepEqual(JSON.parse(readFileSync(API, "utf8")), doc);
  const html = readFileSync(PAGE, "utf8");
  assert.equal(html.match(/<polyline class="frontier"/g).length, SCALES.length);
  assert.equal(html.match(/role="tablist"/g).length, 1);
  for (const id of ["picks", "pareto", "tasks", "prices", "models", "method"]) assert.ok(html.includes(`id="${id}"`), id);
  for (const m of doc.models) assert.ok(html.includes(`<span class="mname">${m.name}</span>`), m.name);
  assert.ok(html.includes("until 2026-12-31") === doc.models.some((m) => m.price.promo_until === "2026-12-31"));
});
