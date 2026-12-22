import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PUB = join(ROOT, "public");
const ID = "cheap-model-orchestration";
const JSON_PATH = join(PUB, "api/v1/studies", `${ID}.json`);
const skip = existsSync(JSON_PATH) ? false : "public/ is not built: run scripts/gate.sh";
const read = (p) => JSON.parse(readFileSync(p, "utf8"));
const frac = ([k, n]) => Number.isInteger(k) && Number.isInteger(n) && k >= 0 && k <= n;

const ATTEMPT_KEYS = ["cost_usd", "solved", "strategy", "task", "tests_passed", "tests_total"];
const RAW_KEYS = new Set(["failures", "predictions", "answers", "warning", "warnings_text", "script", "quote", "evidence", "trajectory", "questions", "verdicts"]);

function keysDeep(value, out = new Set()) {
  if (Array.isArray(value)) value.forEach((v) => keysDeep(v, out));
  else if (value && typeof value === "object") {
    for (const [k, v] of Object.entries(value)) {
      out.add(k);
      keysDeep(v, out);
    }
  }
  return out;
}

test("study data adds up", { skip }, () => {
  const s = read(JSON_PATH);
  assert.equal(s.kind, "study");
  for (const a of s.attempts) {
    assert.deepEqual(Object.keys(a).sort(), ATTEMPT_KEYS);
    assert.ok(a.tests_passed <= a.tests_total);
    assert.equal(a.solved, a.tests_passed === a.tests_total);
  }
  let pooled = [0, 0];
  for (const st of s.strategies) {
    const mine = s.attempts.filter((a) => a.strategy === st.id);
    assert.equal(st.attempts, mine.length, st.id);
    assert.equal(st.solved, mine.filter((a) => a.solved).length, st.id);
    assert.ok(st.ci95[0] <= st.solved / st.attempts && st.solved / st.attempts <= st.ci95[1], st.id);
    if (st.id !== "tested") pooled = [pooled[0] + st.solved, pooled[1] + st.attempts];
  }
  assert.equal(s.attempts.length, s.strategies.reduce((n, st) => n + st.attempts, 0));
  assert.deepEqual([s.pooled.solved, s.pooled.attempts], pooled);
  for (const g of s.gap.tasks) {
    assert.ok(frac(g.public_sol) && frac(g.public_deepseek) && frac(g.ours), g.task);
    const mine = s.attempts.filter((a) => a.task === g.task);
    assert.deepEqual(g.ours, [mine.filter((a) => a.solved).length, mine.length], g.task);
  }
  const spent = s.spend.reduce((n, r) => n + r.usd, 0);
  assert.ok(Math.abs(spent - s.spend_total_usd) < 0.01);
  assert.ok(s.early.random_band.lo < 0.5 && 0.5 < s.early.random_band.hi);
  for (const series of s.early.series) for (const [, v] of series.points) assert.ok(v >= 0 && v <= 1, series.id);
  for (const r of [...s.doubts.rows, ...s.checks.fail_rate]) assert.ok(frac(r.solved) && frac(r.failed), r.name);
  for (const r of s.checks.warnings) assert.ok(frac(r.confirmed) && frac(r.false_alarm), r.name);
  for (const c of s.repair.cases) for (const arm of ["check", "review"]) assert.ok(c[arm].checks_green <= c[arm].checks);
});

test("study data carries aggregates only", { skip }, () => {
  const found = [...keysDeep(read(JSON_PATH))].filter((k) => RAW_KEYS.has(k));
  assert.deepEqual(found, []);
});

test("study is frozen at publication and listed in the index", { skip }, () => {
  const s = read(JSON_PATH);
  const name = `${s.id}@${s.version}.json`;
  const frozen = readFileSync(join(ROOT, "data/archive", name));
  assert.deepEqual(JSON.parse(frozen), s);
  assert.deepEqual(readFileSync(join(PUB, "archive", name)), frozen);
  const entry = read(join(PUB, "api/v1/index.json")).studies.find((x) => x.id === ID);
  assert.ok(entry.archive.endsWith(`/archive/${name}`));
  assert.equal(entry.sha256, createHash("sha256").update(frozen).digest("hex"));
});

test("study page has every chart, its sources and a share image", { skip }, () => {
  const html = readFileSync(join(PUB, "studies", ID, "index.html"), "utf8");
  const cards = ["gap", "strategies", "tiles", "cost", "early", "warnings", "pfail", "doubts", "tested", "checks", "family", "repair-check", "repair-review", "spend"];
  for (const c of cards) assert.match(html, new RegExp(`id="${c}-${ID}"`), c);
  assert.ok((html.match(/<svg[^>]*class="chart-svg/g) || []).length >= cards.length);
  assert.match(html, /href="https:\/\/www\.tbench\.ai\/leaderboard"/);
  assert.match(html, new RegExp(`/archive/${ID}@`));
  const og = html.match(/<meta property="og:image" content="[^"]*(\/og\/study-[^"?]+\.png)[^"]*"/);
  assert.ok(og, "og:image");
  assert.ok(existsSync(join(PUB, og[1])));
});
