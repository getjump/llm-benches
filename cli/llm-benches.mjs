#!/usr/bin/env node
import { readFileSync, writeFileSync, existsSync, mkdirSync, renameSync, statSync, copyFileSync, chmodSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { join, dirname } from "node:path";

const VERSION = "0.1.1";
const SCHEMA = 1;
const ROLES_URL = "https://bench.getjump.me/api/v1/presets/roles.json";
const CACHE = join(process.env.XDG_CACHE_HOME || join(homedir(), ".cache"), "llm-benches", "roles.json");
const CONFIG_HOME = process.env.XDG_CONFIG_HOME || join(homedir(), ".config");
const OMP_LEVELS = new Set(["off", "minimal", "low", "medium", "high", "xhigh", "max", "auto"]);
const FLAGS = new Set(["yes", "json", "help", "offline", "version"]);

const USAGE = `llm-benches ${VERSION}: model roles from bench.getjump.me for coding agents

Usage:
  node llm-benches.mjs show  [--profile quality|value] [--exclude a,b] [--json]
  node llm-benches.mjs diff  --agent omp|opencode [options]
  node llm-benches.mjs apply --agent omp|opencode [options] --yes
  node llm-benches.mjs check --agent omp|opencode [options]

Options:
  --profile NAME   quality (default) or value
  --agent NAME     omp (~/.omp/agent/config.yml) or opencode (~/.config/opencode/opencode.json[c])
  --config PATH    config file to read and edit instead of the default
  --preset NAME    omp only: edit modelPresets.NAME.modelRoles instead of the root modelRoles
  --exclude LIST   skip candidates by vendor, model id or OpenRouter slug prefix, comma-separated
  --roles SRC      roles document URL or file (default ${ROLES_URL})
  --offline        use the cached roles document only
  --json           machine-readable output
  --yes            apply: write the changes (otherwise apply only prints the diff)

apply touches model values only, keeps effort suffixes (:high, #high), comments and
formatting, and writes a backup next to the file first. check exits with 1 when the
config differs from the recommendations, so it fits a cron job or a login hook.
Model refs use OpenRouter (openrouter/<slug>); the agent needs an OpenRouter provider.`;

function parseArgs(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "-h") { out.help = true; continue; }
    if (!a.startsWith("--")) { out._.push(a); continue; }
    const eq = a.indexOf("=");
    if (eq > 0) { out[a.slice(2, eq)] = a.slice(eq + 1); continue; }
    const name = a.slice(2);
    if (FLAGS.has(name)) out[name] = true;
    else if (i + 1 < argv.length) out[name] = argv[++i];
    else throw new Error(`--${name} needs a value`);
  }
  return out;
}

function warn(msg) {
  process.stderr.write(`note: ${msg}\n`);
}

function checkDoc(doc) {
  if (!doc || typeof doc !== "object" || !doc.rankings || !doc.profiles) throw new Error("not a roles document");
  if (doc.schema > SCHEMA) throw new Error(`roles schema ${doc.schema} is newer than this client supports (${SCHEMA}); download the client again from ${doc.client || "bench.getjump.me/cli/llm-benches.mjs"}`);
  return doc;
}

async function loadRoles(src, offline) {
  if (src && !/^https?:\/\//.test(src)) return { doc: checkDoc(JSON.parse(readFileSync(src, "utf8"))), from: src };
  const url = src || ROLES_URL;
  if (!offline) {
    try {
      const res = await fetch(url, { signal: AbortSignal.timeout(15000), headers: { accept: "application/json", "user-agent": `llm-benches-cli/${VERSION}` } });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const text = await res.text();
      const doc = checkDoc(JSON.parse(text));
      mkdirSync(dirname(CACHE), { recursive: true });
      writeFileSync(CACHE, text);
      return { doc, from: url };
    } catch (e) {
      if (!existsSync(CACHE)) throw new Error(`cannot load ${url}: ${e.message}`);
      warn(`${url}: ${e.message}; using the copy cached on ${new Date(statSync(CACHE).mtimeMs).toISOString().slice(0, 10)}`);
    }
  }
  if (!existsSync(CACHE)) throw new Error(`no cached roles document at ${CACHE}`);
  return { doc: checkDoc(JSON.parse(readFileSync(CACHE, "utf8"))), from: CACHE };
}

function isExcluded(c, list) {
  const slug = (c.openrouter || "").toLowerCase();
  return list.some((x) => slug === x || slug.startsWith(`${x}/`) || (c.vendor || "").toLowerCase() === x || c.id === x);
}

function resolvePicks(doc, profileName, exclude) {
  const profile = doc.profiles[profileName];
  if (!profile) throw new Error(`unknown profile ${profileName}; known: ${Object.keys(doc.profiles).join(", ")}`);
  const out = {};
  for (const [role, rid] of Object.entries(profile.roles)) {
    const ranking = doc.rankings[rid];
    if (!ranking) throw new Error(`profile ${profileName} names an unknown ranking ${rid}`);
    const left = ranking.candidates.filter((c) => !isExcluded(c, exclude));
    out[role] = { ranking: rid, index: ranking.index, rule: ranking.rule, pick: left[0] || null, alternatives: left.slice(1, 3) };
  }
  return out;
}

function evidence(c, index) {
  if (!c) return "";
  const score = c.index?.[index];
  const price = c.price_blended_usd == null ? "price n/a" : `$${Number(c.price_blended_usd).toFixed(2)}/M blended`;
  return `${index} ${score == null ? "n/a" : score.toFixed(1)}, ${price}`;
}

function splitOmp(value) {
  const i = value.lastIndexOf(":");
  if (i > 0 && OMP_LEVELS.has(value.slice(i + 1))) return [value.slice(0, i), value.slice(i)];
  return [value, ""];
}

function splitOpencode(value) {
  const i = value.indexOf("#");
  return i > 0 ? [value.slice(0, i), value.slice(i)] : [value, ""];
}

function indentOf(line) {
  return line.length - line.trimStart().length;
}

function isFiller(line) {
  const t = line.trim();
  return t === "" || t.startsWith("#");
}

function escRe(s) {
  return s.replace(/[.*+?^$()|[\]{}\\]/g, "\\$&");
}

function yamlBlock(lines, from, to, indent, key) {
  const re = new RegExp(`^ {${indent}}${escRe(key)}:\\s*(?:#.*)?$`);
  const inline = new RegExp(`^ {${indent}}${escRe(key)}:\\s*\\S`);
  for (let i = from; i < to; i++) {
    if (isFiller(lines[i]) || indentOf(lines[i]) !== indent) continue;
    if (inline.test(lines[i]) && !re.test(lines[i])) throw new Error(`${key} uses inline YAML; only block mappings are supported`);
    if (!re.test(lines[i])) continue;
    let end = i + 1;
    while (end < to && (isFiller(lines[end]) || indentOf(lines[end]) > indent)) end++;
    while (end > i + 1 && lines[end - 1].trim() === "") end--;
    const first = lines.slice(i + 1, end).find((l) => !isFiller(l));
    return { line: i, start: i + 1, end, child: first ? indentOf(first) : indent + 2 };
  }
  return null;
}

function yamlScalar(rest) {
  const m = /^(\s*)("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^#]*?)(\s*(?:#.*)?)$/.exec(rest);
  if (!m) return null;
  const raw = m[2];
  let value = raw;
  if (raw.startsWith('"')) value = JSON.parse(raw);
  else if (raw.startsWith("'")) value = raw.slice(1, -1).replace(/''/g, "'");
  return { lead: m[1], raw, value, tail: m[3], quote: raw[0] === '"' || raw[0] === "'" ? raw[0] : "" };
}

function yamlQuote(value, quote) {
  if (quote === '"') return JSON.stringify(value);
  if (quote === "'") return `'${value.replace(/'/g, "''")}'`;
  return value;
}

function ompTargets() {
  return ["default", "impl", "smol", "slow", "plan"].map((role) => ({ key: role, role, insert: true }));
}

function editOmp(text, picks, opts) {
  const eol = text.includes("\r\n") ? "\r\n" : "\n";
  const lines = text.split(/\r?\n/);
  let scope = { start: 0, end: lines.length, child: 0 };
  let where = "modelRoles";
  if (opts.preset) {
    const presets = yamlBlock(lines, 0, lines.length, 0, "modelPresets");
    if (!presets) throw new Error("no modelPresets block in the config");
    const one = yamlBlock(lines, presets.start, presets.end, presets.child, opts.preset);
    if (!one) throw new Error(`no preset ${opts.preset} under modelPresets`);
    scope = one;
    where = `modelPresets.${opts.preset}.modelRoles`;
  }
  let block = yamlBlock(lines, scope.start, scope.end, scope.child, "modelRoles");
  if (!block) {
    if (opts.preset) throw new Error(`preset ${opts.preset} has no modelRoles block`);
    if (lines.length && lines[lines.length - 1] === "") lines.pop();
    lines.push("modelRoles:");
    lines.push("");
    block = { line: lines.length - 2, start: lines.length - 1, end: lines.length - 1, child: 2 };
  }
  const changes = [];
  const inserts = [];
  for (const t of ompTargets()) {
    const pick = picks[t.role]?.pick;
    const re = new RegExp(`^ {${block.child}}${escRe(t.key)}:(.*)$`);
    let at = -1;
    for (let i = block.start; i < block.end; i++) if (!isFiller(lines[i]) && indentOf(lines[i]) === block.child && re.test(lines[i])) at = i;
    if (!pick) {
      changes.push({ key: `${where}.${t.key}`, role: t.role, action: "no-candidate" });
      continue;
    }
    if (at < 0) {
      inserts.push(`${" ".repeat(block.child)}${t.key}: ${pick.ref}`);
      changes.push({ key: `${where}.${t.key}`, role: t.role, action: "insert", from: null, to: pick.ref, pick });
      continue;
    }
    const sc = yamlScalar(re.exec(lines[at])[1]);
    if (!sc || typeof sc.value !== "string" || sc.value === "") {
      changes.push({ key: `${where}.${t.key}`, role: t.role, action: "skip", reason: "value is not a plain string", pick });
      continue;
    }
    const [base, suffix] = splitOmp(sc.value);
    const next = pick.ref + suffix;
    if (base === pick.ref) {
      changes.push({ key: `${where}.${t.key}`, role: t.role, action: "same", from: sc.value, to: sc.value, pick });
      continue;
    }
    lines[at] = `${" ".repeat(block.child)}${t.key}:${sc.lead || " "}${yamlQuote(next, sc.quote)}${sc.tail}`;
    changes.push({ key: `${where}.${t.key}`, role: t.role, action: "update", from: sc.value, to: next, pick });
  }
  if (inserts.length) lines.splice(block.end, 0, ...inserts);
  return { changes, text: lines.join(eol) };
}

function parseJsonc(text) {
  let i = 0;
  const fail = (m) => { throw new Error(`JSONC: ${m} at offset ${i}`); };
  const ws = () => {
    for (;;) {
      const c = text[i];
      if (c === " " || c === "\t" || c === "\n" || c === "\r" || c === "﻿") i++;
      else if (c === "/" && text[i + 1] === "/") { while (i < text.length && text[i] !== "\n") i++; }
      else if (c === "/" && text[i + 1] === "*") { const j = text.indexOf("*/", i + 2); if (j < 0) fail("unclosed comment"); i = j + 2; }
      else return;
    }
  };
  const str = () => {
    const start = i++;
    while (i < text.length && text[i] !== '"') { if (text[i] === "\\") i++; i++; }
    if (text[i] !== '"') fail("unclosed string");
    i++;
    return { type: "string", start, end: i, value: JSON.parse(text.slice(start, i)) };
  };
  const lit = /-?\d[\d.eE+-]*|true|false|null/y;
  const value = () => {
    ws();
    const c = text[i];
    if (c === "{") return obj();
    if (c === "[") return arr();
    if (c === '"') return str();
    lit.lastIndex = i;
    const m = lit.exec(text);
    if (!m) fail("unexpected token");
    const start = i;
    i += m[0].length;
    return { type: "literal", start, end: i };
  };
  const obj = () => {
    const node = { type: "object", start: i++, entries: [] };
    for (;;) {
      ws();
      if (text[i] === "}") { node.end = ++i; return node; }
      if (text[i] !== '"') fail("expected a key");
      const k = str();
      ws();
      if (text[i] !== ":") fail("expected ':'");
      i++;
      node.entries.push({ key: k.value, value: value() });
      ws();
      if (text[i] === ",") i++;
      else if (text[i] !== "}") fail("expected ',' or '}'");
    }
  };
  const arr = () => {
    const node = { type: "array", start: i++, items: [] };
    for (;;) {
      ws();
      if (text[i] === "]") { node.end = ++i; return node; }
      node.items.push(value());
      ws();
      if (text[i] === ",") i++;
      else if (text[i] !== "]") fail("expected ',' or ']'");
    }
  };
  const root = value();
  ws();
  if (i < text.length) fail("trailing content");
  if (root.type !== "object") fail("the root is not an object");
  return root;
}

function member(obj, key) {
  let hit = null;
  for (const e of obj.entries) if (e.key === key) hit = e;
  return hit;
}

function lineIndent(text, pos) {
  const s = text.lastIndexOf("\n", pos - 1) + 1;
  return /^[ \t]*/.exec(text.slice(s))[0];
}

function opencodeTargets(root) {
  const agents = member(root, "agents") || !member(root, "agent") ? "agents" : "agent";
  return [
    { path: ["model"], role: "default", insert: true },
    { path: [agents, "build", "model"], role: "impl", insert: false },
    { path: [agents, "plan", "model"], role: "plan", insert: true },
    { path: [agents, "title", "model"], role: "smol", insert: false },
    { path: ["small_model"], role: "smol", insert: false },
  ];
}

function opencodeEdit(text, t, ref, unit) {
  const root = parseJsonc(text);
  let obj = root;
  let depth = 0;
  for (; depth < t.path.length - 1; depth++) {
    const e = member(obj, t.path[depth]);
    if (!e) break;
    if (e.value.type !== "object") return { action: "skip", reason: `${t.path.slice(0, depth + 1).join(".")} is not an object` };
    obj = e.value;
  }
  if (depth === t.path.length - 1) {
    const e = member(obj, t.path[depth]);
    if (e) {
      if (e.value.type !== "string") return { action: "skip", reason: "value is not a string" };
      const [base, suffix] = splitOpencode(e.value.value);
      if (base === ref) return { action: "same", from: e.value.value, to: e.value.value };
      const next = ref + suffix;
      return { action: "update", from: e.value.value, to: next, text: text.slice(0, e.value.start) + JSON.stringify(next) + text.slice(e.value.end) };
    }
  }
  if (!t.insert) return { action: "absent" };
  const rest = t.path.slice(depth);
  const pad = lineIndent(text, obj.start);
  const ind = (n) => pad + unit.repeat(n);
  let body = JSON.stringify(ref);
  for (let k = rest.length - 1; k >= 1; k--) body = `{\n${ind(k + 1)}${JSON.stringify(rest[k])}: ${body}\n${ind(k)}}`;
  const line = `${JSON.stringify(rest[0])}: ${body}`;
  const at = obj.start + 1;
  const add = obj.entries.length ? `\n${ind(1)}${line},` : `\n${ind(1)}${line}\n${pad}`;
  const close = obj.entries.length ? text.slice(at) : text.slice(at).replace(/^\s*/, "");
  return { action: "insert", from: null, to: ref, text: text.slice(0, at) + add + close };
}

function editOpencode(text, picks) {
  const unit = (/\n([ \t]+)"/.exec(text) || [null, "  "])[1];
  const targets = opencodeTargets(parseJsonc(text));
  const changes = [];
  for (const t of targets) {
    const pick = picks[t.role]?.pick;
    const key = t.path.join(".");
    if (!pick) {
      changes.push({ key, role: t.role, action: "no-candidate" });
      continue;
    }
    const r = opencodeEdit(text, t, pick.ref, unit);
    if (r.action === "absent") continue;
    if (r.text) text = r.text;
    changes.push({ key, role: t.role, action: r.action, from: r.from ?? null, to: r.to ?? null, reason: r.reason, pick });
  }
  const root = parseJsonc(text);
  for (const c of changes) {
    if (c.action !== "update" && c.action !== "insert") continue;
    let node = root;
    for (const k of c.key.split(".")) node = node && node.type === "object" ? member(node, k)?.value : null;
    if (!node || node.value !== c.to) throw new Error(`self-check failed for ${c.key}; nothing was written`);
  }
  return { changes, text };
}

function defaultConfig(agent) {
  if (agent === "omp") return join(homedir(), ".omp", "agent", "config.yml");
  const dir = join(CONFIG_HOME, "opencode");
  for (const name of ["opencode.jsonc", "opencode.json"]) if (existsSync(join(dir, name))) return join(dir, name);
  return join(dir, "opencode.json");
}

function plan(agent, file, picks, opts) {
  const exists = existsSync(file);
  if (!exists && agent === "omp") throw new Error(`no omp config at ${file}; pass --config`);
  const before = exists ? readFileSync(file, "utf8") : '{\n  "$schema": "https://opencode.ai/config.json"\n}\n';
  const r = agent === "omp" ? editOmp(before, picks, opts) : editOpencode(before, picks);
  if (agent === "omp") {
    const again = editOmp(r.text, picks, opts);
    if (again.changes.some((c) => c.action === "update" || c.action === "insert")) throw new Error("self-check failed: a second pass still finds changes; nothing was written");
  }
  return { file, exists, before, after: r.text, changes: r.changes };
}

function stamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}

function write(p) {
  const target = p.exists ? realpathSync(p.file) : p.file;
  let backup = null;
  if (p.exists) {
    backup = `${target}.bak.llm-benches.${stamp()}`;
    copyFileSync(target, backup);
  } else {
    mkdirSync(dirname(target), { recursive: true });
  }
  const tmp = `${target}.tmp-llm-benches-${process.pid}`;
  writeFileSync(tmp, p.after);
  if (p.exists) chmodSync(tmp, statSync(target).mode & 0o777);
  renameSync(tmp, target);
  return { target, backup };
}

const MARK = { update: "~", insert: "+", same: "=", skip: "!", "no-candidate": "!" };

function printPlan(agent, p, meta, onlyDiff) {
  const head = `${agent} ${p.file}${p.exists ? "" : " (new file)"}, profile ${meta.profile}, data ${meta.version}`;
  const rows = p.changes.filter((c) => !onlyDiff || c.action === "update" || c.action === "insert");
  console.log(head);
  for (const c of rows) {
    const ev = c.pick ? `  [${evidence(c.pick, meta.picks[c.role].index)}]` : "";
    if (c.action === "update") console.log(`  ${MARK.update} ${c.key}: ${c.from} -> ${c.to}${ev}`);
    else if (c.action === "insert") console.log(`  ${MARK.insert} ${c.key}: ${c.to}${ev}`);
    else if (c.action === "same") console.log(`  ${MARK.same} ${c.key}: ${c.to}`);
    else if (c.action === "skip") console.log(`  ${MARK.skip} ${c.key}: skipped, ${c.reason}`);
    else console.log(`  ${MARK["no-candidate"]} ${c.key}: no candidate left after --exclude`);
  }
}

function printShow(meta) {
  console.log(`profile ${meta.profile}: ${meta.doc.profiles[meta.profile].description}`);
  console.log(`data ${meta.version} from ${meta.from}`);
  for (const [role, r] of Object.entries(meta.picks)) {
    const lane = meta.doc.roles?.[role] ? ` (${meta.doc.roles[role]})` : "";
    console.log(`\n${role}${lane}: ${r.rule}`);
    if (!r.pick) { console.log("  no candidate"); continue; }
    console.log(`  ${r.pick.ref}  ${r.pick.model}, ${evidence(r.pick, r.index)}`);
    for (const a of r.alternatives) console.log(`    or ${a.ref}  ${a.model}, ${evidence(a, r.index)}`);
  }
}

function slim(c) {
  const { pick, ...rest } = c;
  return pick ? { ...rest, model: pick.model, page: pick.page } : rest;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.version) { console.log(VERSION); return 0; }
  const cmd = args._[0];
  if (args.help || !cmd || !["show", "diff", "apply", "check"].includes(cmd)) {
    console.log(USAGE);
    return args.help ? 0 : 2;
  }
  const profile = args.profile || "quality";
  const exclude = (args.exclude || "").split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
  const { doc, from } = await loadRoles(args.roles, args.offline);
  const picks = resolvePicks(doc, profile, exclude);
  const meta = { doc, from, profile, picks, version: doc.data_version || doc.generated_at };
  if (cmd === "show") {
    if (args.json) console.log(JSON.stringify({ profile, data_version: meta.version, source: from, picks }, null, 2));
    else printShow(meta);
    return 0;
  }
  const agent = args.agent;
  if (agent !== "omp" && agent !== "opencode") throw new Error("--agent must be omp or opencode");
  if (args.preset && agent !== "omp") throw new Error("--preset applies to omp only");
  const file = args.config || defaultConfig(agent);
  const p = plan(agent, file, picks, { preset: args.preset });
  const pending = p.changes.filter((c) => c.action === "update" || c.action === "insert");
  if (args.json) {
    const out = { agent, file, profile, data_version: meta.version, changes: p.changes.map(slim) };
    if (cmd === "apply" && args.yes && pending.length) Object.assign(out, write(p));
    console.log(JSON.stringify(out, null, 2));
    return cmd === "check" && pending.length ? 1 : 0;
  }
  if (cmd === "check") {
    if (!pending.length) { console.log(`${agent}: up to date with the ${profile} profile (data ${meta.version})`); return 0; }
    printPlan(agent, p, meta, true);
    console.log(`${pending.length} change(s) recommended. Review: node llm-benches.mjs diff --agent ${agent}${args.preset ? ` --preset ${args.preset}` : ""}`);
    return 1;
  }
  printPlan(agent, p, meta, false);
  if (agent === "omp" && pending.length && /^\s*fallbackChains:/m.test(p.before)) warn("retry.fallbackChains is not edited; check that it still matches the new roles");
  const moved = [...new Set(pending.filter((c) => c.from && c.from.split("/")[0] !== c.to.split("/")[0]).map((c) => c.from.split("/")[0]))];
  if (moved.length) warn(`provider changes from ${moved.join(", ")} to openrouter: these calls will bill through OpenRouter and need its key in ${agent}`);
  if (!pending.length) { console.log("nothing to change"); return 0; }
  if (cmd === "diff" || !args.yes) {
    if (cmd === "apply") console.log("dry run: add --yes to write these changes");
    return 0;
  }
  const w = write(p);
  console.log(`wrote ${w.target}${w.backup ? `, backup ${w.backup}` : ""}`);
  return 0;
}

main().then((code) => { process.exitCode = code; }, (e) => { process.stderr.write(`error: ${e.message}\n`); process.exitCode = 2; });
