import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { handle } from "../functions/mcp.js";
import { allModels, compare, findModel, pick, tied } from "../src/picks.mjs";
import { comparisonHtml } from "../src/compare.mjs";

const PUBLIC = join(dirname(fileURLToPath(import.meta.url)), "..", "public");
const file = join(PUBLIC, "api/v1/picks.json");
const skip = !existsSync(file) && "run build.py first";
const doc = skip ? null : JSON.parse(readFileSync(file, "utf8"));

const row = (id, score, se, cost, vendor = "V") => ({ id, model: id.toUpperCase(), vendor, openrouter: `v/${id}`, score, se, cost_usd: cost, setup: null, source_url: "https://x.test/" });
const small = {
  version: "t", page: "", not_covered: [{ id: "writing", name: "Writing", why: "No data." }],
  tasks: [{ id: "t", name: "T", hint: "", benchmark: "B", measure: "M", unit: "percent", cost_kind: "list_price", cost_label: "C", test: "", caveats: [], status: "tie",
    rows: [row("a", 70, 2.5, 16, "One"), row("b", 65, 2.6, 6, "Two"), row("c", 60, 2.7, 1.7, "One"), row("d", 50, 2.7, 3, "Two"), row("e", 40, 2.7, null)] }],
};

test("a tie is the interval of the difference, not the overlap of two intervals", () => {
  assert.equal(tied({ id: "a", score: 70, se: 2.5 }, { id: "b", score: 63.1, se: 2.5 }), true);
  assert.equal(tied({ id: "a", score: 70, se: 2.5 }, { id: "b", score: 63, se: 2.5 }), false);
  assert.equal(tied({ id: "a", score: 70, se: null }, { id: "b", score: 70, se: 2 }), null);
  assert.equal(tied({ id: "a", tied_with: ["b"] }, { id: "b" }), true);
});

test("pick takes the cheapest tied model and applies the limits before the test", () => {
  const all = pick(small, { task: "t" });
  assert.deepEqual([all.status, all.recommendation.id, all.best_score.id, all.tied.length], ["tie", "b", "a", 2]);
  assert.deepEqual(all.weaker_but_cheaper.map((r) => r.id), ["c"]);
  const cheap = pick(small, { task: "t", max_cost_usd: 2 });
  assert.deepEqual([cheap.status, cheap.recommendation.id], ["clear", "c"]);
  assert.equal(pick(small, { task: "t", exclude_vendors: ["one"] }).recommendation.id, "b");
  assert.equal(pick(small, { task: "t", max_cost_usd: 0.1 }).status, "not_enough_data");
  assert.equal(pick(small, { task: "writing" }).reason, "No data.");
});

test("the browser and the server code agree with picks.json", { skip }, () => {
  assert.ok(doc.tasks.length >= 4);
  for (const t of doc.tasks) {
    const got = pick(doc, { task: t.id });
    assert.deepEqual([got.status, got.best_score.id, got.recommendation.id], [t.status, t.best, t.cheapest_tied], t.id);
    assert.deepEqual(got.tied.map((r) => r.id), t.tied, t.id);
    for (const r of t.rows) assert.ok(r.source_url && Number.isFinite(r.score), r.id);
  }
});

test("the comparison on the page is the one the script draws", { skip }, () => {
  const page = readFileSync(join(PUBLIC, "compare/index.html"), "utf8");
  const [a, b] = [...page.matchAll(/<option value="([^"]+)" selected>/g)].map((m) => m[1]);
  assert.ok(page.includes(`aria-live="polite">${comparisonHtml(doc, a, b)}</div>`));
  let pairs = 0;
  for (const m of readFileSync(join(PUBLIC, "sitemap.xml"), "utf8").matchAll(/\/compare\/([^/]+)-vs-([^/]+)\//g)) {
    const html = readFileSync(join(PUBLIC, "compare", `${m[1]}-vs-${m[2]}`, "index.html"), "utf8");
    assert.ok(html.includes(comparisonHtml(doc, m[1], m[2])), m[0]);
    pairs++;
  }
  assert.ok(pairs > 5);
});

test("model names resolve, and an ambiguous name returns choices", { skip }, () => {
  assert.equal(findModel(doc, "Claude Opus 5.6").model.id, "claude-opus-5.6");
  assert.equal(findModel(doc, "opus 5.6").model.id, "claude-opus-5.6");
  assert.equal(findModel(doc, "openai/gpt-6.3-astra").model.id, "gpt-6.3-astra");
  assert.equal(findModel(doc, "gemini").model, null);
  assert.ok(findModel(doc, "gemini").suggestions.length > 1);
  assert.equal(findModel(doc, "").model, null);
  for (const m of allModels(doc)) assert.equal(findModel(doc, m.model).model.id, m.id);
});

const VERSION = "2026-07-28";
const env = { ASSETS: { fetch: async () => new Response(JSON.stringify(doc ?? small)) } };
const send = (body, headers = {}, method = "POST") =>
  handle(new Request("https://bench.test/mcp", { method, headers: { "content-type": "application/json", ...headers }, ...(method === "POST" ? { body: typeof body === "string" ? body : JSON.stringify(body) } : {}) }), env);
const modern = (method, params = {}, headers = {}) =>
  send(
    { jsonrpc: "2.0", id: 1, method, params: { ...params, _meta: { "io.modelcontextprotocol/protocolVersion": VERSION, "io.modelcontextprotocol/clientInfo": { name: "t", version: "1" }, "io.modelcontextprotocol/clientCapabilities": {} } } },
    { "mcp-protocol-version": VERSION, "mcp-method": method, ...(params.name ? { "mcp-name": params.name } : {}), ...headers },
  );
const result = async (res) => (await res.json()).result;

test("MCP 2026-07-28: discover, list, call", { skip }, async () => {
  const info = await result(await modern("server/discover"));
  assert.equal(info.resultType, "complete");
  assert.ok(info.supportedVersions.includes(VERSION) && info.capabilities.tools && info.ttlMs > 0);
  const { tools } = await result(await modern("tools/list"));
  assert.deepEqual(tools.map((t) => t.name), ["list_tasks", "pick_model", "compare_models"]);
  const call = await result(await modern("tools/call", { name: "pick_model", arguments: { task: "coding-agent" } }));
  assert.equal(call.isError, false);
  assert.equal(call.structuredContent.recommendation.id, doc.tasks[0].cheapest_tied);
  assert.deepEqual(JSON.parse(call.content[0].text), call.structuredContent);
  const gap = await result(await modern("tools/call", { name: "pick_model", arguments: { task: "translation" } }));
  assert.equal(gap.structuredContent.status, "not_enough_data");
  const pair = await result(await modern("tools/call", { name: "compare_models", arguments: { model_a: "opus 5.6", model_b: "gpt-6.3-astra" } }));
  assert.equal(pair.structuredContent.shared.find((s) => s.task === "coding-agent").verdict, compare(doc, "claude-opus-5.6", "gpt-6.3-astra").shared.find((s) => s.task === "coding-agent").verdict);
});

test("MCP 2026-07-28: header and version errors", { skip }, async () => {
  const cases = [
    [await modern("tools/list", {}, { "mcp-method": "tools/call" }), 400, -32020],
    [await modern("tools/call", { name: "list_tasks" }, { "mcp-name": "pick_model" }), 400, -32020],
    [await send({ jsonrpc: "2.0", id: 1, method: "server/discover" }), 400, -32020],
    [await send({ jsonrpc: "2.0", id: 1, method: "tools/list" }, { "mcp-protocol-version": "2030-01-01" }), 400, -32022],
    [await modern("resources/list"), 404, -32601],
    [await modern("initialize"), 404, -32601],
  ];
  for (const [res, status, code] of cases) {
    assert.equal(res.status, status);
    assert.equal((await res.json()).error.code, code);
  }
});

test("MCP: older clients work with initialize", { skip }, async () => {
  const init = await result(await send({ jsonrpc: "2.0", id: 0, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } } }));
  assert.equal(init.protocolVersion, "2025-06-18");
  assert.equal(init.resultType, undefined);
  const note = await send({ jsonrpc: "2.0", method: "notifications/initialized" });
  assert.deepEqual([note.status, await note.text()], [202, ""]);
  assert.deepEqual(await result(await send({ jsonrpc: "2.0", id: 2, method: "ping" })), {});
  const call = await result(await send({ jsonrpc: "2.0", id: "x", method: "tools/call", params: { name: "list_tasks" } }, { "mcp-protocol-version": "2025-06-18" }));
  assert.equal(call.structuredContent.tasks.length, doc.tasks.length);
});

test("MCP: bad input", { skip }, async () => {
  assert.equal((await send("{")).status, 400);
  assert.equal((await send([{ jsonrpc: "2.0", id: 1, method: "ping" }])).status, 400);
  assert.equal((await send("x".repeat(40000))).status, 413);
  assert.equal((await send({ jsonrpc: "2.0", id: 1, method: "ping" }, { origin: "null" })).status, 403);
  assert.equal((await send({ jsonrpc: "2.0", id: 1, method: "ping" }, { origin: "https://claude.ai" })).status, 200);
  const get = await send(null, {}, "GET");
  assert.deepEqual([get.status, get.headers.get("allow")], [405, "POST, OPTIONS"]);
  assert.equal((await send(null, {}, "OPTIONS")).status, 204);
  const call = (args, name = "pick_model") => send({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args } }).then((r) => r.json());
  for (const args of [{}, { task: 5 }, { task: "chat", max_cost_usd: "1" }, { task: "chat", exclude_vendors: "x" }, { task: "chat", budget: 1 }]) assert.equal((await call(args)).result.isError, true, JSON.stringify(args));
  assert.match((await call({ model_a: "nope", model_b: "opus 5.6" }, "compare_models")).result.content[0].text, /No data for model_a/);
  assert.equal((await call({}, "constructor")).error.code, -32602);
});
