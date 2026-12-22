#!/usr/bin/env node
// Daily automatic refresh of the site data. The owner approved automatic publishing on 2026-12-22.
//
//   node scripts/auto_refresh.mjs [--dry-run] [--accept-alarms] [--notify] [--state DIR]
//
// Run it in a checkout used for nothing else (the launchd job uses a git worktree reset to
// origin/main before each run). Steps:
//   1. Score tables for /overall/ (scripts/refresh_scores.py). Kept only when a table gained or
//      lost a model or a non-LMArena score changed; then OpenRouter prices are snapshotted too
//      and the overall index gets a new frozen version.
//   2. Roles, providers and subscriptions (scripts/export_modelfit.mjs). Kept only when role
//      picks, Pareto sets, the frontier, the model list or the subscription ranking changed.
//   3. Decision models (scripts/refresh_decisions.py). Kept when anything except the version and
//      the source release changed. A suspicious change holds back data/decisions.json only: a 3x
//      price jump, a lost price, a 3-point score change, a lost score, a measured model that left
//      every catalog, a pick without a model, or a new Decision Index version.
//   4. If anything was kept: changelog entry, scripts/gate.sh, commit of data/ only, push to
//      main, wrangler deploy, and a check that the live JSON matches the build.
// Publishing stops, and a report is written, when the new data looks wrong: a cost that moved
// from measured to estimated, a 3x cost jump, a 3-point intelligence jump, a new AA index
// version, a build warning, a failed gate, or a change outside data/. --accept-alarms publishes
// anyway after a person has read the report. --dry-run stops before the commit.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const { fitDiff, formatDiff, scoresDiff, decisionsDiff, changelogEntry } = await import(pathToFileURL(path.join(ROOT, "scripts", "fit_lib.mjs")).href);

const argv = process.argv.slice(2);
const has = (name) => argv.includes(`--${name}`);
const flag = (name, fallback) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 ? argv[i + 1] : fallback;
};
const STATE = flag("state", path.join(os.homedir(), "Library", "Application Support", "llm-benches", "auto-refresh"));
const SITE = "https://bench.getjump.me";
const CATALOG = path.join(os.homedir(), ".cache", "modelfit", "catalog.json");
const PY = path.join(ROOT, ".venv", "bin", "python");
const today = new Date().toISOString().slice(0, 10);
fs.mkdirSync(STATE, { recursive: true });

const log = [];
const say = (line) => {
  log.push(line);
  console.log(line);
};

function run(cmd, args, { allowFail = false, timeout = 15 * 60 * 1000 } = {}) {
  const r = spawnSync(cmd, args, { cwd: ROOT, encoding: "utf8", timeout, maxBuffer: 64 * 1024 * 1024 });
  const out = `${r.stdout ?? ""}${r.stderr ?? ""}`;
  if (r.status !== 0 && !allowFail) throw new Error(`${path.basename(cmd)} ${args.join(" ")} exited ${r.status}: ${out.slice(-800)}`);
  return { status: r.status, out };
}
const git = (...args) => run("git", args).out.trim();
const readJson = (rel) => JSON.parse(fs.readFileSync(path.join(ROOT, rel), "utf8"));
const headJson = (rel) => JSON.parse(git("show", `HEAD:${rel}`));
const restore = (...rels) => run("git", ["checkout", "--", ...rels]);

function notify(title, text) {
  if (!has("notify") || process.platform !== "darwin") return;
  const q = (s) => JSON.stringify(String(s).slice(0, 220));
  spawnSync("osascript", ["-e", `display notification ${q(text)} with title ${q(title)}`]);
}

function finish(status, summary, { notifyTitle = null, dedupe = false } = {}) {
  const report = [`# llm-benches auto refresh ${today}: ${status}`, "", summary, "", "```", ...log, "```", ""].join("\n");
  fs.writeFileSync(path.join(STATE, "latest.md"), report);
  fs.writeFileSync(path.join(STATE, `${today}.md`), report);
  const lastFile = path.join(STATE, "notified.json");
  const signature = crypto.createHash("sha256").update(`${status}\n${summary}`).digest("hex");
  const last = fs.existsSync(lastFile) ? JSON.parse(fs.readFileSync(lastFile, "utf8")).signature : null;
  if (notifyTitle && !(dedupe && signature === last)) {
    notify(notifyTitle, `${summary.slice(0, 160)} Report: ${path.join(STATE, "latest.md")}`);
    if (has("notify")) fs.writeFileSync(lastFile, JSON.stringify({ date: today, status, signature }) + "\n");
  }
  if (status === "no changes" && !notifyTitle && has("notify")) fs.rmSync(lastFile, { force: true });
  fs.rmSync(path.join(STATE, "lock"), { recursive: true, force: true });
  process.exit(status === "published" || status === "no changes" || status === "dry run" ? 0 : status === "needs review" ? 2 : 1);
}

const lock = path.join(STATE, "lock");
try {
  fs.mkdirSync(lock);
} catch {
  const age = (Date.now() - fs.statSync(lock).mtimeMs) / 3.6e6;
  if (age < 2) {
    console.error(`another run holds ${lock}`);
    process.exit(1);
  }
  fs.rmSync(lock, { recursive: true, force: true });
  fs.mkdirSync(lock);
}

try {
  if (git("status", "--porcelain")) throw new Error(`${ROOT} has local changes; the refresh runs only in a clean checkout`);
  const base = git("rev-parse", "HEAD");
  say(`base ${base.slice(0, 7)} in ${ROOT}`);
  const alarms = [];
  const notes = [];

  // 1. score tables
  let scores = null;
  let overallVersion = null;
  const archive = (v) => fs.existsSync(path.join(ROOT, "data", "archive", `overall@${v}.json`));
  let revision = 1;
  while (archive(revision > 1 ? `${today}.${revision}` : today)) revision++;
  const sr = run(PY, ["scripts/refresh_scores.py", "--date", today, "--revision", String(revision)], { allowFail: true, timeout: 10 * 60 * 1000 });
  if (sr.status !== 0) {
    notes.push(`score tables not refreshed: ${sr.out.trim().split("\n").at(-1)}`);
    restore("data/external/scores.json");
  } else {
    scores = scoresDiff(headJson("data/external/scores.json"), readJson("data/external/scores.json"));
    if (scores.significant) {
      overallVersion = readJson("data/external/scores.json").version;
      run(PY, ["scripts/snapshot_prices.py", "--date", today], { timeout: 5 * 60 * 1000 });
      say(`scores: new overall version ${overallVersion}`);
      for (const a of scores.added) say(`  new ${a.model} in ${a.family}: ${a.score}`);
      for (const c of scores.changed.filter((c) => c.family !== "lmarena-text")) say(`  changed ${c.model} in ${c.family}: ${c.before} -> ${c.after}`);
      for (const r of scores.removed) say(`  gone ${r.model} from ${r.family}`);
    } else {
      say("scores: no new models or results (LMArena drift ignored)");
      restore("data/external/scores.json");
    }
    const prefix = "on OpenRouter, in a Terminal-Bench table, not in data/models.json:";
    const line = sr.out.split("\n").find((l) => l.startsWith(prefix)) ?? "";
    const seenFile = path.join(STATE, "untracked.json");
    const seen = new Set(fs.existsSync(seenFile) ? JSON.parse(fs.readFileSync(seenFile, "utf8")) : []);
    const current = line.slice(prefix.length).split(",").map((x) => x.trim()).filter((x) => x && x !== "-");
    const fresh = current.filter((x) => !seen.has(x));
    if (fresh.length && seen.size) notes.push(`new in a Terminal-Bench table and on OpenRouter, not in data/models.json (add it to track it in /overall/): ${fresh.join(", ")}`);
    if (!has("dry-run")) fs.writeFileSync(seenFile, JSON.stringify([...new Set([...seen, ...current])].sort(), null, 1) + "\n");
  }

  // 2. roles, providers, subscriptions
  let fit = null;
  let rankingChanged = false;
  const fitFiles = ["data/fit.json", "data/providers.json", "data/subscriptions.json"];
  const catalogAge = (() => {
    try {
      return (Date.now() - Date.parse(JSON.parse(fs.readFileSync(CATALOG, "utf8")).generated_at)) / 3.6e6;
    } catch {
      return Infinity;
    }
  })();
  if (!(catalogAge <= 24)) {
    notes.push(`modelfit catalog is ${Math.round(catalogAge)} hours old; roles not refreshed (check com.getjump.modelfit-refresh)`);
  } else {
    const ex = run(process.execPath, ["scripts/export_modelfit.mjs"], { allowFail: true, timeout: 10 * 60 * 1000 });
    if (ex.status !== 0) {
      notes.push(`roles export failed: ${ex.out.trim().split("\n").at(-1)}`);
      restore(...fitFiles);
    } else {
      const oldFit = headJson("data/fit.json");
      const newFit = readJson("data/fit.json");
      fit = fitDiff(oldFit, newFit);
      rankingChanged = JSON.stringify(headJson("data/subscriptions.json").ranking) !== JSON.stringify(readJson("data/subscriptions.json").ranking);
      alarms.push(...fit.alarms.map((a) => `roles: ${a.kind} ${a.id} ${a.before} -> ${a.after}`));
      if (oldFit.aa_index_version !== newFit.aa_index_version) alarms.push(`roles: AA index version ${oldFit.aa_index_version} -> ${newFit.aa_index_version}`);
      if (fit.changes.length || rankingChanged || alarms.length) {
        say("roles:");
        for (const l of formatDiff(fit).split("\n")) say(`  ${l}`);
        if (rankingChanged) say("  subscription ranking changed");
      } else {
        say("roles: no changes in picks, Pareto sets, frontier or ranking (price drift ignored)");
        restore(...fitFiles);
        fit = null;
      }
    }
  }

  // 3. decision models
  let decisions = null;
  let held = null;
  const decisionNotes = [];
  const decisionsFile = "data/decisions.json";
  const dr = run(PY, ["scripts/refresh_decisions.py", ...(has("accept-alarms") ? ["--force"] : [])], { allowFail: true, timeout: 5 * 60 * 1000 });
  if (dr.status !== 0) {
    decisionNotes.push(`decision models not refreshed: ${dr.out.trim().split("\n").at(-1)}`);
    restore(decisionsFile);
  } else {
    decisions = decisionsDiff(headJson(decisionsFile), readJson(decisionsFile));
    for (const l of decisions.lines) say(`decisions: ${l}`);
    for (const a of decisions.alarms) say(`ALARM decisions: ${a}`);
    if (!decisions.significant) {
      say("decisions: no changes");
      restore(decisionsFile);
      decisions = null;
    } else if (decisions.alarms.length && !has("accept-alarms")) {
      held = `Decision models not published: ${decisions.alarms.length} alarm(s). ${decisions.alarms[0]}. To publish them and accept every other alarm: cd "${ROOT}" && git fetch -q origin && git reset -q --hard origin/main && node scripts/auto_refresh.mjs --accept-alarms --notify`;
      restore(decisionsFile);
      decisions = null;
    }
    const prefix = "not in decision-map.json:";
    const unmapped = (dr.out.split("\n").find((l) => l.startsWith(prefix)) ?? "").slice(prefix.length).split(",").map((x) => x.trim()).filter(Boolean);
    const seenFile = path.join(STATE, "unmapped-decisions.json");
    const seen = new Set(fs.existsSync(seenFile) ? JSON.parse(fs.readFileSync(seenFile, "utf8")) : []);
    const fresh = unmapped.filter((x) => !seen.has(x));
    if (fresh.length) decisionNotes.push(`new decision models in the catalogs, not in data/external/decision-map.json (add them to show them on /decisions/): ${fresh.join(", ")}`);
    if (!has("dry-run")) fs.writeFileSync(seenFile, JSON.stringify([...new Set([...seen, ...unmapped])].sort(), null, 1) + "\n");
  }
  notes.push(...decisionNotes);

  if (!scores?.significant && !fit && !decisions) {
    for (const n of notes) say(`note: ${n}`);
    if (held) finish("needs review", [held, ...notes].join(" "), { notifyTitle: "llm-benches: update needs review", dedupe: true });
    finish("no changes", notes.length ? `Nothing to publish. ${notes.join(" ")}` : "Nothing to publish.", notes.length ? { notifyTitle: "llm-benches auto refresh", dedupe: true } : {});
  }

  // 4. changelog, gate, commit, push, deploy
  const fitNow = readJson("data/fit.json");
  const names = new Map((fitNow.chart?.points ?? []).map((p) => [p.id, p.name]));
  const changelog = readJson("data/changelog.json");
  const entry = changelogEntry(today, { scores, overallVersion, fit, names, rankingChanged, decisions }, new Set(changelog.entries.map((e) => e.id)));
  changelog.entries.unshift(entry);
  fs.writeFileSync(path.join(ROOT, "data", "changelog.json"), JSON.stringify(changelog, null, 2) + "\n");
  say(`changelog: ${entry.id}: ${entry.body}`);

  const gate = run("scripts/gate.sh", [], { allowFail: true, timeout: 20 * 60 * 1000 });
  const warnings = gate.out.split("\n").filter((l) => /^warning/i.test(l.trim()));
  say(`gate: ${gate.status === 0 ? "ok" : "failed"}${gate.out.match(/ℹ pass \d+/)?.[0] ? `, ${gate.out.match(/ℹ pass \d+/)[0].slice(2)} tests` : ""}`);
  if (gate.status !== 0) alarms.push(`gate failed: ${gate.out.trim().split("\n").slice(-3).join(" / ")}`);
  for (const w of warnings) alarms.push(`build: ${w.trim()}`);
  const outside = run("git", ["status", "--porcelain"]).out.split("\n").filter((l) => l && !/^.. data\//.test(l));
  if (outside.length) alarms.push(`changes outside data/: ${outside.join(", ")}`);
  for (const n of notes) say(`note: ${n}`);
  for (const a of alarms) say(`ALARM ${a}`);

  const summary = [entry.body, held, ...decisionNotes].filter(Boolean).join(" ");
  if (alarms.length && !has("accept-alarms")) {
    finish("needs review", `Not published: ${alarms.length} alarm(s). ${alarms[0]}. Would publish: ${summary} To publish anyway: cd "${ROOT}" && git fetch -q origin && git reset -q --hard origin/main && node scripts/auto_refresh.mjs --accept-alarms --notify`, { notifyTitle: "llm-benches: update needs review", dedupe: true });
  }
  if (has("dry-run")) finish("dry run", `Would publish: ${summary}`);

  git("add", "--", "data");
  const msg = `data: automatic refresh ${today}\n\n${entry.body}\n`;
  const commit = spawnSync("git", ["commit", "-q", "-F", "-"], { cwd: ROOT, input: msg, encoding: "utf8" });
  if (commit.status !== 0) throw new Error(`git commit failed: ${commit.stderr || commit.stdout}`);
  const sha = git("rev-parse", "HEAD");
  if (sha === base) throw new Error("nothing was committed");
  say(`commit ${sha.slice(0, 7)}`);
  run("git", ["push", "origin", "HEAD:main"], { timeout: 2 * 60 * 1000 });
  say("pushed to main");
  const dep = run("wrangler", ["pages", "deploy", "public", "--project-name", "llm-benches", "--branch", "main", "--commit-hash", sha, "--commit-message", `data: automatic refresh ${today}`], { timeout: 10 * 60 * 1000 });
  const url = dep.out.match(/https:\/\/[0-9a-f]+\.llm-benches\.pages\.dev/)?.[0];
  say(`deployed ${url ?? "(no deployment url in wrangler output)"}`);

  const files = ["api/v1/index.json", "api/v1/fit.json", "api/v1/overall.json", "api/v1/decisions.json", "api/v1/presets/decisions.json"];
  const local = Object.fromEntries(files.map((f) => [f, crypto.createHash("sha256").update(fs.readFileSync(path.join(ROOT, "public", f))).digest("hex")]));
  let mismatch = files;
  for (let i = 0; i < 6 && mismatch.length; i++) {
    await new Promise((r) => setTimeout(r, 20000));
    const live = await Promise.all(
      files.map(async (f) => {
        try {
          const res = await fetch(`${SITE}/${f}?v=${sha.slice(0, 7)}`, { headers: { "user-agent": "llm-benches-auto-refresh" } });
          return crypto.createHash("sha256").update(Buffer.from(await res.arrayBuffer())).digest("hex");
        } catch {
          return null;
        }
      }),
    );
    mismatch = files.filter((f, j) => live[j] !== local[f]);
  }
  if (mismatch.length) throw new Error(`deployed, but the live site does not match the build: ${mismatch.join(", ")}`);
  say("live JSON matches the build");
  finish("published", summary, { notifyTitle: "llm-benches updated" });
} catch (err) {
  say(`ERROR ${err.message}`);
  finish("failed", err.message, { notifyTitle: "llm-benches auto refresh failed", dedupe: true });
}
