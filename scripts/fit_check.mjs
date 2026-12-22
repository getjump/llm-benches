#!/usr/bin/env node
// Daily check: did the modelfit catalog change what /roles/ and /subscriptions/ show?
//
//   node scripts/fit_check.mjs [--notify] [--state DIR] [--max-age-hours 24]
//
// Compares a fresh export (written to the state folder, never to data/) with the live
// https://bench.getjump.me/api/v1/fit.json, or with data/fit.json when the site cannot be
// reached. Writes latest.md and a dated report to the state folder. With --notify it shows a
// macOS notification when the changes differ from the last notified ones.
// It reads ~/.cache/modelfit/catalog.json and does not refresh it: the launchd job
// com.getjump.modelfit-refresh does that every 6 hours. A catalog older than --max-age-hours
// is reported as an alarm. No model calls; network only for the live JSON files.
// Changes nothing on the site: updating stays a manual export, build and deploy.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const { fitDiff, formatDiff } = await import(pathToFileURL(path.join(ROOT, "scripts", "fit_lib.mjs")).href);

const argv = process.argv.slice(2);
const has = (name) => argv.includes(`--${name}`);
const flag = (name, fallback) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 ? argv[i + 1] : fallback;
};
const STATE = flag("state", path.join(os.homedir(), "Library", "Application Support", "llm-benches", "fit-check"));
const MAX_AGE_H = Number(flag("max-age-hours", "24"));
const LIVE = flag("live", "https://bench.getjump.me/api/v1/fit.json");
const CATALOG = path.join(os.homedir(), ".cache", "modelfit", "catalog.json");
const today = new Date().toISOString().slice(0, 10);
const tmp = path.join(STATE, "export");
fs.mkdirSync(tmp, { recursive: true });

function notify(title, text) {
  if (!has("notify") || process.platform !== "darwin") return;
  const q = (s) => JSON.stringify(String(s).slice(0, 220));
  spawnSync("osascript", ["-e", `display notification ${q(text)} with title ${q(title)}`]);
}

function fail(message) {
  fs.writeFileSync(path.join(STATE, "latest.md"), `# fit check ${today}: failed\n\n${message}\n`);
  notify("llm-benches fit check failed", message);
  console.error(message);
  process.exit(1);
}

function catalogAgeHours() {
  try {
    const at = JSON.parse(fs.readFileSync(CATALOG, "utf8")).generated_at;
    return (Date.now() - Date.parse(at)) / 3.6e6;
  } catch {
    return Infinity;
  }
}

async function publishedJson(name) {
  const url = LIVE.replace(/fit\.json$/, name);
  try {
    const res = await fetch(url, { headers: { "user-agent": "llm-benches-fit-check" }, signal: AbortSignal.timeout(30000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return { from: url, doc: await res.json() };
  } catch {
    const local = path.join(ROOT, "data", name);
    return { from: `${local} (site not reachable)`, doc: JSON.parse(fs.readFileSync(local, "utf8")) };
  }
}
const { from: publishedFrom, doc: published } = await publishedJson("fit.json");
const { doc: subsBefore } = await publishedJson("subscriptions.json");
const previous = path.join(tmp, "published-fit.json");
fs.writeFileSync(previous, JSON.stringify(published));

const out = { fit: path.join(tmp, "fit.json"), providers: path.join(tmp, "providers.json"), subscriptions: path.join(tmp, "subscriptions.json") };
const exp = spawnSync(
  process.execPath,
  [path.join(ROOT, "scripts", "export_modelfit.mjs"), "--previous", previous, "--out", out.fit, "--providers-out", out.providers, "--subscriptions-out", out.subscriptions],
  { cwd: ROOT, encoding: "utf8", timeout: 10 * 60 * 1000 },
);
if (exp.status !== 0) fail(`export_modelfit.mjs exited ${exp.status}: ${(exp.stderr || exp.stdout || "").slice(-600)}`);

const fresh = JSON.parse(fs.readFileSync(out.fit, "utf8"));
const diff = fitDiff(published, fresh);
const catalogAge = catalogAgeHours();
if (!(catalogAge <= MAX_AGE_H)) diff.alarms.push({ kind: "catalog_stale", id: CATALOG, before: null, after: `${Math.round(catalogAge)} hours old` });

const subsAfter = JSON.parse(fs.readFileSync(out.subscriptions, "utf8"));
const rankingChanged = JSON.stringify(subsBefore.ranking) !== JSON.stringify(subsAfter.ranking);
if (rankingChanged) diff.changes.push({ kind: "subscription_ranking", before: subsBefore.ranking, after: subsAfter.ranking });

const counts = {
  added: diff.changes.find((c) => c.kind === "models_added")?.ids.length ?? 0,
  removed: diff.changes.find((c) => c.kind === "models_removed")?.ids.length ?? 0,
  picks: diff.changes.filter((c) => c.kind === "pick").length,
  frontier: diff.changes.some((c) => c.kind === "frontier"),
  ranking: rankingChanged,
  alarms: diff.alarms.length,
};
const parts = [
  counts.added && `${counts.added} new models`,
  counts.removed && `${counts.removed} removed`,
  counts.picks && `${counts.picks} role picks changed`,
  counts.frontier && "frontier changed",
  counts.ranking && "subscription ranking changed",
  counts.alarms && `${counts.alarms} data alarms`,
].filter(Boolean);
const summary = parts.length ? parts.join(", ") : "no changes";

const report = [
  `# fit check ${today}: ${summary}`,
  "",
  `Compared with ${publishedFrom}. The modelfit catalog is ${Number.isFinite(catalogAge) ? Math.round(catalogAge) : "?"} hours old.`,
  "",
  "```",
  formatDiff(diff),
  ...(rankingChanged ? [`subscription ranking: ${subsBefore.ranking.join(", ")} -> ${subsAfter.ranking.join(", ")}`] : []),
  "```",
  "",
  parts.length
    ? "To publish: `node scripts/export_modelfit.mjs`, review `git diff data/`, run `scripts/gate.sh`, then commit, merge and deploy as usual."
    : "Nothing to publish.",
  "",
].join("\n");
fs.writeFileSync(path.join(STATE, "latest.md"), report);
fs.writeFileSync(path.join(STATE, `${today}.md`), report);
fs.writeFileSync(path.join(STATE, "latest.json"), JSON.stringify({ date: today, summary, counts, diff }, null, 2) + "\n");

const signature = crypto.createHash("sha256").update(JSON.stringify([diff.changes, diff.alarms.map((a) => [a.kind, a.id])])).digest("hex");
const lastFile = path.join(STATE, "notified.json");
const last = fs.existsSync(lastFile) ? JSON.parse(fs.readFileSync(lastFile, "utf8")).signature : null;
if (has("notify")) {
  if (!parts.length) fs.rmSync(lastFile, { force: true });
  else if (signature !== last) {
    notify("llm-benches: modelfit changed", `${summary}. Report: ${path.join(STATE, "latest.md")}`);
    fs.writeFileSync(lastFile, JSON.stringify({ date: today, signature, summary }) + "\n");
  }
}
console.log(report);
