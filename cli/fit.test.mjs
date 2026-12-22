import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const ROLES = join(ROOT, "public", "roles", "index.html");
const LIB = join(ROOT, "scripts", "fit_lib.mjs");
const { preferAA, previousAA, carryForwardAA, carriedAsOf, fitDiff, scoresDiff, decisionsDiff, changelogEntry } = await import(pathToFileURL(LIB).href);

const PREV = {
  catalog_generated_at: "2026-12-21T05:39:33Z",
  chart: {
    points: [
      { id: "a/old", effort: "max", intelligence: 55.13, cost_per_task_usd: 12.2, cost_source: "aa" },
      { id: "a/kept", effort: "max", intelligence: 50, cost_per_task_usd: 9, cost_source: "aa_carried", aa_as_of: "2026-12-01T00:00:00Z" },
      { id: "b/estimate", effort: null, intelligence: 30, cost_per_task_usd: 0.5, cost_source: "calibration" },
    ],
    frontier: ["a/old"],
  },
  roles: [{ name: "slow", pick: { id: "a/old", effort: "high" }, pareto: ["a/old"],
    candidates: [{ id: "a/old", effort: "high", intelligence: 53.9, task_cost_usd: 2.4, task_cost_source: "aa" }] }],
};

test("preferAA keeps AA values when there are any", () => {
  const vals = [{ v: 55, effort: null, src: "openrouter" }, { v: 54.6, effort: "max", src: "aa" }];
  assert.deepEqual(preferAA(vals), [vals[1]]);
  assert.deepEqual(preferAA([vals[0]]), [vals[0]]);
  assert.deepEqual(preferAA(undefined), []);
});

test("previousAA reads measured values only, with their measurement date", () => {
  const prev = previousAA(PREV);
  assert.equal(prev.get("a/old").as_of, "2026-12-21T05:39:33Z");
  assert.equal(prev.get("a/old").cost.get("max"), 12.2);
  assert.equal(prev.get("a/old").cost.get("high"), 2.4);
  assert.equal(prev.get("a/old").intelligence.get("high"), 53.9);
  assert.equal(prev.get("a/kept").as_of, "2026-12-01T00:00:00Z");
  assert.equal(prev.has("b/estimate"), false);
});

test("carryForwardAA restores lost AA data and leaves measured models alone", () => {
  const models = [
    { id: "a/old", name: "Old", axes: { "aa.intelligence": [{ v: 55, effort: null, src: "openrouter" }] } },
    { id: "a/fresh", axes: { "aa.intelligence": [{ v: 60, effort: "max", src: "aa" }] }, task_cost: [{ usd: 5, effort: "max", src: "aa" }] },
    { id: "c/new", axes: {} },
  ];
  const { models: out, carried } = carryForwardAA(models, previousAA(PREV));
  assert.deepEqual(carried, [{ id: "a/old", name: "Old", as_of: "2026-12-21T05:39:33Z", cost: true, intelligence: true }]);
  const old = out[0];
  assert.deepEqual(old.task_cost.map((x) => [x.effort, x.usd, x.carried]).sort(), [["high", 2.4, true], ["max", 12.2, true]]);
  assert.equal(preferAA(old.axes["aa.intelligence"]).length, 2);
  assert.equal(carriedAsOf(old), "2026-12-21T05:39:33Z");
  assert.equal(out[1], models[1]);
  assert.equal(out[2], models[2]);
  assert.equal(models[0].task_cost, undefined, "input is not mutated");
});

test("fitDiff reports new models, pick and frontier changes, and suspicious data", () => {
  const next = structuredClone(PREV);
  next.catalog_generated_at = "2026-12-22T13:35:49Z";
  next.chart.points[0] = { ...next.chart.points[0], cost_per_task_usd: 0.74, cost_source: "calibration" };
  next.chart.points[1] = { ...next.chart.points[1], cost_per_task_usd: 40 };
  next.chart.points.push({ id: "a/new", effort: "max", intelligence: 64.8, cost_per_task_usd: 11.6, cost_source: "aa" });
  next.chart.frontier = ["a/old", "a/new"];
  next.roles[0].pick = { id: "a/new", effort: "high" };
  const d = fitDiff(PREV, next);
  const kinds = d.changes.map((c) => c.kind);
  assert.deepEqual(kinds, ["models_added", "pick", "frontier"]);
  assert.deepEqual(d.changes[0].ids, ["a/new"]);
  assert.equal(d.changes[1].after, "a/new:high");
  assert.deepEqual(d.alarms.map((a) => [a.kind, a.id]), [["cost_source", "a/old"], ["cost_jump", "a/kept"]]);
});

test("fitDiff treats carried AA values as measured", () => {
  const next = structuredClone(PREV);
  next.chart.points[0] = { ...next.chart.points[0], cost_source: "aa_carried", aa_as_of: PREV.catalog_generated_at };
  assert.deepEqual(fitDiff(PREV, next).alarms, []);
});

test("every frontier model on the all-models chart of /roles/ has a label", { skip: existsSync(ROLES) ? false : "public/ is not built" }, () => {
  const page = readFileSync(ROLES, "utf8");
  const start = page.indexOf('id="run-all"');
  const open = page.indexOf('<svg class="chart-svg', start);
  const svg = page.slice(open, page.indexOf("</svg>", open));
  const fit = JSON.parse(readFileSync(join(ROOT, "data", "fit.json"), "utf8"));
  const names = new Map(fit.chart.points.map((p) => [p.id, p.name]));
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const missing = fit.chart.frontier.map((id) => names.get(id)).filter((n) => !svg.includes(`>${esc(n)}</text>`));
  assert.deepEqual(missing, []);
});

test("scoresDiff ignores LMArena rating drift but counts new models and other changes", () => {
  const row = (bench, version, model, score) => ({ bench, version, model, score });
  const before = { rows: [row("lmarena-text", "2026-12-18", "A", 1500), row("gpqa-diamond", "Epoch", "A", 90), row("terminal-bench", "4.1", "B", 60)] };
  const drift = { rows: [row("lmarena-text", "2026-12-20", "A", 1501.5), row("gpqa-diamond", "Epoch", "A", 90), row("terminal-bench", "4.1", "B", 60)] };
  assert.equal(scoresDiff(before, drift).significant, false);
  const fresh = { rows: [...drift.rows, row("terminal-bench", "4.1", "C", 70), row("terminal-bench", "4.1", "C", 72)] };
  const d = scoresDiff(before, fresh);
  assert.equal(d.significant, true);
  assert.deepEqual(d.added, [{ family: "terminal-bench 4.1", model: "C", score: 72 }]);
  const moved = { rows: [row("lmarena-text", "2026-12-18", "A", 1500), row("gpqa-diamond", "Epoch", "A", 91), row("terminal-bench", "4.1", "B", 60)] };
  assert.equal(scoresDiff(before, moved).significant, true);
});

test("changelogEntry writes plain sentences and a free id", () => {
  const scores = { significant: true, added: [{ family: "terminal-bench 4.1", model: "Claude Opus 5.6", score: 70 }], removed: [], changed: [] };
  const fit = { changes: [{ kind: "pick", role: "slow", before: "a/x:high", after: "a/y:high" }] };
  const names = new Map([["a/x", "X"], ["a/y", "Y"]]);
  const e = changelogEntry("2026-12-23", { scores, overallVersion: "2026-12-23", fit, names }, new Set(["2026-12-23-auto-refresh"]));
  assert.equal(e.id, "2026-12-23-auto-refresh-2");
  assert.equal(e.url, "/overall/");
  assert.match(e.body, /version 2026-12-23\. New results: Claude Opus 5\.6 in terminal-bench 4\.1\./);
  assert.match(e.body, /Role slow: the pick is now Y \(was X\)\./);
});

const DEC = JSON.parse(readFileSync(join(ROOT, "data", "decisions.json"), "utf8"));
const decisionModel = (doc, id) => doc.models.find((m) => m.id === id);

test("decisionsDiff ignores a new date and source release", () => {
  const next = structuredClone(DEC);
  next.version = "2099-01-01";
  next.sources[0].release = "v9";
  next.sources[0].sha256 = "0";
  assert.deepEqual(decisionsDiff(DEC, next), { lines: [], alarms: [], significant: false });
});

test("decisionsDiff reports small changes without an alarm", () => {
  const next = structuredClone(DEC);
  const m = next.models.find((x) => x.price.usd_per_1k && x.scores.decision_index !== null);
  m.price.usd_per_1k *= 1.5;
  m.scores.decision_index += 1;
  next.tasks[0].pick = next.models.find((x) => x.id !== next.tasks[0].pick).id;
  const d = decisionsDiff(DEC, next);
  assert.deepEqual(d.alarms, []);
  assert.equal(d.lines.length, 3);
  assert.ok(d.lines[0].includes(m.name));
});

test("decisionsDiff raises an alarm for each suspicious change", () => {
  const paid = DEC.models.filter((m) => m.price.usd_per_1k && m.scores.decision_index !== null).map((m) => m.id);
  const cases = [
    [(d) => (decisionModel(d, paid[0]).price.usd_per_1k *= 3), /price \$/],
    [(d) => (decisionModel(d, paid[0]).price.usd_per_1k /= 4), /price \$/],
    [(d) => (decisionModel(d, paid[0]).price.usd_per_1k = null), /paid price disappeared/],
    [(d) => (decisionModel(d, paid[0]).scores.decision_index -= 5), /Decision Index/],
    [(d) => (decisionModel(d, paid[0]).scores.decision_index = null), /no score/],
    [(d) => (d.models = d.models.filter((m) => m.id !== paid[0])), /left every catalog/],
    [(d) => (d.picks.media = null), /no pick for audio/],
    [(d) => (d.sources.find((s) => s.id === "decision_index").name = "Decision Index 9"), /new benchmark version/],
  ];
  for (const [change, expected] of cases) {
    const next = structuredClone(DEC);
    change(next);
    assert.match(decisionsDiff(DEC, next).alarms.join("; "), expected);
  }
});

test("changelogEntry points to /decisions/ when only decision models changed", () => {
  const decisions = { lines: ["Prices per 1,000 decisions: A, $0.1 to $0.2."] };
  const e = changelogEntry("2026-12-23", { decisions });
  assert.equal(e.url, "/decisions/");
  assert.equal(e.title, "Data refresh: decision models");
  assert.equal(e.body, decisions.lines[0]);
  assert.equal(changelogEntry("2026-12-23", { fit: { changes: [] }, decisions }).url, "/roles/");
});
