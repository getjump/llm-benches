import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, writeFileSync, readFileSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const CLI = join(dirname(fileURLToPath(import.meta.url)), "llm-benches.mjs");

function cand(id, vendor, slug, coding, overall, price) {
  return {
    model: id, id, vendor, ref: `openrouter/${slug}`, openrouter: slug, canonical: slug,
    index: { overall, coding, general: null }, families: { overall: 3, coding: 2, general: 0 },
    price_blended_usd: price, page: `https://example.test/models/${id}/`,
  };
}

const ROLES = {
  schema: 1,
  data_version: "2026-12-04",
  roles: { default: "main", impl: "code", smol: "cheap", slow: "reason", plan: "plan" },
  rankings: {
    coding: { index: "coding", rule: "best coding", candidates: [cand("sol", "OpenAI", "openai/sol", 91, 76, 32), cand("neon", "Google", "google/neon", 90, 90, 48)] },
    reasoning: { index: "overall", rule: "best overall", candidates: [cand("neon", "Google", "google/neon", 90, 90, 48), cand("sol", "OpenAI", "openai/sol", 91, 76, 32)] },
    cheap: { index: "coding", rule: "cheap", candidates: [cand("ember", "Meta", "meta/ember", 54, 54, 1.6)] },
  },
  profiles: { quality: { description: "q", roles: { default: "coding", impl: "coding", smol: "cheap", slow: "reasoning", plan: "reasoning" } } },
};

function setup(name, text) {
  const dir = mkdtempSync(join(tmpdir(), "llm-benches-"));
  const roles = join(dir, "roles.json");
  writeFileSync(roles, JSON.stringify(ROLES));
  const file = join(dir, name);
  if (text != null) writeFileSync(file, text);
  return { dir, roles, file };
}

function run(args, env = {}) {
  const r = spawnSync(process.execPath, [CLI, ...args], { encoding: "utf8", env: { ...process.env, XDG_CACHE_HOME: tmpdir(), ...env } });
  return { code: r.status, out: r.stdout, err: r.stderr };
}

function stripJsonc(text) {
  return JSON.parse(text.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "").replace(/,(\s*[}\]])/g, "$1"));
}

const OMP = `defaultThinkingLevel: auto
# roles
modelRoles:
  smol: openrouter/deepseek/flash:low
  impl: openrouter/deepseek/flash:high  # main lane
  judge: typesafe/jev-1.14.0
  web: web/parallel
  default: "openrouter/deepseek/flash:max"
retry:
  fallbackChains:
    default:
      - openrouter/deepseek/flash
modelPresets:
  cheap:
    modelRoles:
      default: openrouter/deepseek/flash
      smol: openrouter/deepseek/flash:auto
    defaultThinkingLevel: auto
`;

test("omp apply keeps suffixes, comments, quotes and untouched roles", () => {
  const s = setup("config.yml", OMP);
  const r = run(["apply", "--agent", "omp", "--config", s.file, "--roles", s.roles, "--yes"]);
  assert.equal(r.code, 0, r.err);
  const out = readFileSync(s.file, "utf8");
  assert.match(out, /^  smol: openrouter\/meta\/ember:low$/m);
  assert.match(out, /^  impl: openrouter\/openai\/sol:high  # main lane$/m);
  assert.match(out, /^  default: "openrouter\/openai\/sol:max"$/m);
  assert.match(out, /^  judge: typesafe\/jev-1.14.0$/m);
  assert.match(out, /^  web: web\/parallel$/m);
  assert.match(out, /^  slow: openrouter\/google\/neon$/m);
  assert.match(out, /^  plan: openrouter\/google\/neon$/m);
  assert.match(out, /^      default: openrouter\/deepseek\/flash$/m);
  assert.match(out, /^      - openrouter\/deepseek\/flash$/m);
  assert.ok(out.indexOf("  plan: openrouter/google/neon") < out.indexOf("retry:"));
  assert.match(r.err, /fallbackChains/);
  const baks = readdirSync(s.dir).filter((f) => f.startsWith("config.yml.bak.llm-benches."));
  assert.equal(baks.length, 1);
  assert.equal(readFileSync(join(s.dir, baks[0]), "utf8"), OMP);
});

test("omp --preset edits only that preset", () => {
  const s = setup("config.yml", OMP);
  const r = run(["apply", "--agent", "omp", "--preset", "cheap", "--config", s.file, "--roles", s.roles, "--yes"]);
  assert.equal(r.code, 0, r.err);
  const out = readFileSync(s.file, "utf8");
  assert.match(out, /^      default: openrouter\/openai\/sol$/m);
  assert.match(out, /^      smol: openrouter\/meta\/ember:auto$/m);
  assert.match(out, /^      plan: openrouter\/google\/neon$/m);
  assert.match(out, /^  smol: openrouter\/deepseek\/flash:low$/m);
  assert.ok(out.indexOf("      plan: openrouter/google/neon") < out.indexOf("    defaultThinkingLevel: auto"));
});

test("check exits 1 before apply and 0 after; diff and dry-run apply write nothing", () => {
  const s = setup("config.yml", OMP);
  assert.equal(run(["check", "--agent", "omp", "--config", s.file, "--roles", s.roles]).code, 1);
  assert.equal(run(["diff", "--agent", "omp", "--config", s.file, "--roles", s.roles]).code, 0);
  const dry = run(["apply", "--agent", "omp", "--config", s.file, "--roles", s.roles]);
  assert.match(dry.out, /dry run/);
  assert.equal(readFileSync(s.file, "utf8"), OMP);
  run(["apply", "--agent", "omp", "--config", s.file, "--roles", s.roles, "--yes"]);
  const after = run(["check", "--agent", "omp", "--config", s.file, "--roles", s.roles]);
  assert.equal(after.code, 0, after.out);
  assert.match(after.out, /up to date/);
});

const OC = `{
  "$schema": "https://opencode.ai/config.json",
  // primary model
  "model": "opencode-go/deepseek-v4.1-flash#high",
  "agents": {
    "title": { "model": "opencode-go/claude-haiku-5-5#low" },
    "build": {
      "model": "opencode-go/deepseek-v4.1-flash#high", /* keep */
    },
  },
  "plugins": ["a", "b",],
}
`;

test("opencode apply keeps comments and variants and inserts the plan agent", () => {
  const s = setup("opencode.jsonc", OC);
  const r = run(["apply", "--agent", "opencode", "--config", s.file, "--roles", s.roles, "--yes"]);
  assert.equal(r.code, 0, r.err);
  const out = readFileSync(s.file, "utf8");
  assert.match(out, /\/\/ primary model/);
  assert.match(out, /\/\* keep \*\//);
  const cfg = stripJsonc(out);
  assert.equal(cfg.model, "openrouter/openai/sol#high");
  assert.equal(cfg.agents.build.model, "openrouter/openai/sol#high");
  assert.equal(cfg.agents.title.model, "openrouter/meta/ember#low");
  assert.equal(cfg.agents.plan.model, "openrouter/google/neon");
  assert.deepEqual(cfg.plugins, ["a", "b"]);
  assert.equal(cfg.small_model, undefined);
  assert.equal(run(["check", "--agent", "opencode", "--config", s.file, "--roles", s.roles]).code, 0);
});

test("opencode: empty object and a missing file get model and plan", () => {
  const s = setup("opencode.json", "{}\n");
  assert.equal(run(["apply", "--agent", "opencode", "--config", s.file, "--roles", s.roles, "--yes"]).code, 0);
  const cfg = JSON.parse(readFileSync(s.file, "utf8"));
  assert.equal(cfg.model, "openrouter/openai/sol");
  assert.equal(cfg.agents.plan.model, "openrouter/google/neon");
  const n = setup("opencode.json", null);
  assert.equal(run(["apply", "--agent", "opencode", "--config", n.file, "--roles", n.roles, "--yes"]).code, 0);
  const fresh = JSON.parse(readFileSync(n.file, "utf8"));
  assert.equal(fresh.$schema, "https://opencode.ai/config.json");
  assert.equal(fresh.model, "openrouter/openai/sol");
});

test("opencode: deprecated agent key is reused, not duplicated", () => {
  const s = setup("opencode.json", '{\n  "model": "x/y",\n  "agent": {\n    "build": {"model": "x/y"}\n  }\n}\n');
  assert.equal(run(["apply", "--agent", "opencode", "--config", s.file, "--roles", s.roles, "--yes"]).code, 0);
  const cfg = JSON.parse(readFileSync(s.file, "utf8"));
  assert.equal(cfg.agents, undefined);
  assert.equal(cfg.agent.plan.model, "openrouter/google/neon");
  assert.equal(cfg.agent.build.model, "openrouter/openai/sol");
});

test("--exclude falls through to the next candidate", () => {
  const s = setup("config.yml", OMP);
  const r = run(["show", "--roles", s.roles, "--exclude", "google", "--json"]);
  const doc = JSON.parse(r.out);
  assert.equal(doc.picks.plan.pick.id, "sol");
  assert.equal(doc.picks.default.pick.id, "sol");
});

test("broken JSONC is refused and the file stays as it was", () => {
  const bad = '{\n  "model": "x/y",\n  "agents": {\n}\n';
  const s = setup("opencode.json", bad);
  const r = run(["apply", "--agent", "opencode", "--config", s.file, "--roles", s.roles, "--yes"]);
  assert.equal(r.code, 2);
  assert.match(r.err, /JSONC/);
  assert.equal(readFileSync(s.file, "utf8"), bad);
});

test("a newer roles schema is refused", () => {
  const s = setup("x.yml", "");
  writeFileSync(s.roles, JSON.stringify({ ...ROLES, schema: 99 }));
  const r = run(["show", "--roles", s.roles]);
  assert.equal(r.code, 2);
  assert.match(r.err, /newer than this client/);
});

test("the published roles document matches the client", () => {
  const doc = JSON.parse(readFileSync(join(dirname(CLI), "..", "public", "api", "v1", "presets", "roles.json"), "utf8"));
  assert.equal(doc.schema, 1);
  for (const p of Object.values(doc.profiles)) for (const rid of Object.values(p.roles)) assert.ok(doc.rankings[rid]?.candidates.length, rid);
});

test("the client identifies itself with its version when it fetches roles", async () => {
  let ua = null;
  const server = createServer((req, res) => {
    ua = req.headers["user-agent"];
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify(ROLES));
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const cache = mkdtempSync(join(tmpdir(), "llm-benches-cache-"));
  const url = `http://127.0.0.1:${server.address().port}/roles.json`;
  const child = spawn(process.execPath, [CLI, "show", "--roles", url, "--json"], { env: { ...process.env, XDG_CACHE_HOME: cache } });
  const code = await new Promise((r) => child.on("close", r));
  server.close();
  const version = spawnSync(process.execPath, [CLI, "--version"], { encoding: "utf8" }).stdout.trim();
  assert.equal(code, 0);
  assert.equal(ua, `llm-benches-cli/${version}`);
});
