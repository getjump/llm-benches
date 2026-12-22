import { allModels, compare, findModel, pick } from "../src/picks.mjs";
import { recordHit } from "./_count.js";

const MODERN = "2026-07-28";
const LEGACY = ["2025-11-25", "2025-06-18", "2025-03-26"];
const VERSIONS = [MODERN, ...LEGACY];
const META = "io.modelcontextprotocol/";
const SERVER = { name: "llm-benches", title: "LLM Benches", version: "1.0.0" };
const MAX_BODY = 32768;
const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "POST, OPTIONS",
  "access-control-allow-headers": "content-type, accept, authorization, mcp-protocol-version, mcp-method, mcp-name, mcp-session-id",
};
const INSTRUCTIONS =
  "Use this server to choose an LLM for a job or to compare two LLMs on public benchmark results. It reports ties and says when the data is not enough: pass that on to the user and do not turn a tie into a winner. Costs are measured bills or list prices, as each result says.";

const READ_ONLY = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false };
const TOOLS = [
  {
    name: "list_tasks", title: "List kinds of work", annotations: READ_ONLY,
    description: "Kinds of work this site has data for, with the benchmark behind each one, and the kinds of work it cannot answer.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
  },
  {
    name: "pick_model", title: "Pick a model for a job", annotations: READ_ONLY,
    description: "Recommends an LLM for one kind of work: the cheapest model that the data cannot separate from the best score. Also returns all tied models and weaker, cheaper ones. Status is clear, tie or not_enough_data.",
    inputSchema: {
      type: "object",
      properties: {
        task: { type: "string", maxLength: 60, description: "Task id from list_tasks: coding-agent, security-fix, hard-questions or chat." },
        max_cost_usd: { type: "number", minimum: 0, description: "Upper cost limit in USD, in the unit that list_tasks shows for the task." },
        exclude_vendors: { type: "array", items: { type: "string", maxLength: 60 }, maxItems: 30, description: "Vendors to leave out, for example OpenAI." },
      },
      required: ["task"], additionalProperties: false,
    },
  },
  {
    name: "compare_models", title: "Compare two models", annotations: READ_ONLY,
    description: "Compares two LLMs on every benchmark table that has both: scores, 95% margin of the difference, cost, and whether the difference is real or a tie.",
    inputSchema: {
      type: "object",
      properties: {
        model_a: { type: "string", maxLength: 120, description: "Model name or OpenRouter id, for example Claude Opus 5.6." },
        model_b: { type: "string", maxLength: 120, description: "Model name or OpenRouter id." },
      },
      required: ["model_a", "model_b"], additionalProperties: false,
    },
  },
];

class InputError extends Error {}

function text(args, key, max = 120) {
  const v = args[key];
  if (typeof v !== "string" || !v.trim() || v.length > max) throw new InputError(`${key} must be a non-empty string of at most ${max} characters`);
  return v;
}

export function callTool(doc, name, args) {
  const allowed = Object.keys(TOOLS.find((t) => t.name === name).inputSchema.properties);
  const extra = Object.keys(args).filter((k) => !allowed.includes(k));
  if (extra.length) throw new InputError(`Unknown argument: ${extra[0].slice(0, 60)}. Allowed: ${allowed.join(", ") || "none"}`);
  if (name === "list_tasks") {
    return {
      data_version: doc.version, page: doc.page,
      tasks: doc.tasks.map((t) => ({ id: t.id, name: t.name, about: t.hint, benchmark: t.benchmark, models: t.rows.length, cost_meaning: t.cost_label, status: t.status })),
      not_covered: doc.not_covered.map(({ id, name: label, why }) => ({ id, name: label, why })),
    };
  }
  if (name === "pick_model") {
    const max = args.max_cost_usd ?? null;
    const vendors = args.exclude_vendors ?? [];
    if (max !== null && !(Number.isFinite(max) && max >= 0)) throw new InputError("max_cost_usd must be a number, 0 or more");
    if (!Array.isArray(vendors) || vendors.length > 30 || vendors.some((v) => typeof v !== "string" || v.length > 60)) throw new InputError("exclude_vendors must be a list of up to 30 names");
    return pick(doc, { task: text(args, "task", 60), max_cost_usd: max, exclude_vendors: vendors });
  }
  const [a, b] = ["model_a", "model_b"].map((key) => {
    const query = text(args, key);
    const { model, suggestions } = findModel(doc, query);
    if (model) return model;
    const hint = suggestions.length ? `Did you mean: ${suggestions.join(", ")}?` : `Models with data: ${allModels(doc).map((m) => m.model).join(", ")}.`;
    throw new InputError(`No data for ${key} "${query}". ${hint}`);
  });
  if (a.id === b.id) throw new InputError("model_a and model_b are the same model");
  return compare(doc, a.id, b.id);
}

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", "cache-control": "no-store", ...CORS } });
const failure = (id, code, message, status = 200, data) => json({ jsonrpc: "2.0", id: id ?? null, error: { code, message, ...(data ? { data } : {}) } }, status);

function badOrigin(request) {
  const origin = request.headers.get("origin");
  if (origin === null) return false;
  try {
    return !["http:", "https:"].includes(new URL(origin).protocol);
  } catch {
    return true;
  }
}

function headerProblem(request, msg, version) {
  const h = (k) => request.headers.get(k);
  if (h("mcp-protocol-version") !== version) return "MCP-Protocol-Version header does not match the version in _meta";
  if (h("mcp-method") !== msg.method) return "Mcp-Method header does not match the method in the body";
  if (msg.method === "tools/call" && h("mcp-name") !== msg.params?.name) return "Mcp-Name header does not match params.name";
  return null;
}

async function loadPicks(env, request) {
  const res = await env.ASSETS.fetch(new Request(new URL("/api/v1/picks.json", request.url)));
  if (!res.ok) throw new Error(`picks.json: ${res.status}`);
  return res.json();
}

export async function handle(request, env, waitUntil = () => {}) {
  if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
  if (badOrigin(request)) return failure(null, -32600, "Origin is not allowed", 403);
  if (request.method !== "POST") {
    return new Response("This is an MCP server. Add this address to an MCP client. Documentation: /data/#mcp\n", { status: 405, headers: { allow: "POST, OPTIONS", "content-type": "text/plain; charset=utf-8", ...CORS } });
  }
  if (Number(request.headers.get("content-length") || 0) > MAX_BODY) return failure(null, -32600, "Request is too large", 413);
  const body = await request.text();
  if (body.length > MAX_BODY) return failure(null, -32600, "Request is too large", 413);
  let msg;
  try {
    msg = JSON.parse(body);
  } catch {
    return failure(null, -32700, "Body is not valid JSON", 400);
  }
  if (!msg || typeof msg !== "object" || Array.isArray(msg) || msg.jsonrpc !== "2.0" || typeof msg.method !== "string") return failure(null, -32600, "Expected one JSON-RPC 2.0 request", 400);
  if (msg.id === undefined) return new Response(null, { status: 202, headers: CORS });
  const id = msg.id;
  if (typeof id !== "string" && typeof id !== "number") return failure(null, -32600, "id must be a string or a number", 400);

  const asked = msg.params?._meta?.[`${META}protocolVersion`];
  const header = request.headers.get("mcp-protocol-version");
  const modern = asked !== undefined || msg.method === "server/discover" || header === MODERN;
  const version = asked ?? header;
  if (msg.method !== "initialize" && version != null && !VERSIONS.includes(version)) return failure(id, -32022, "Unsupported protocol version", 400, { supported: VERSIONS, requested: String(version).slice(0, 40) });
  if (modern) {
    const problem = headerProblem(request, msg, asked);
    if (problem) return failure(id, -32020, `Header mismatch: ${problem}`, 400);
  }
  const reply = (result, ttl) => json({ jsonrpc: "2.0", id, result: modern ? { resultType: "complete", ...result, ...(ttl ? { ttlMs: ttl, cacheScope: "public" } : {}) } : result });

  if (msg.method === "server/discover") return reply({ supportedVersions: VERSIONS, capabilities: { tools: {} }, instructions: INSTRUCTIONS, _meta: { [`${META}serverInfo`]: SERVER } }, 3600000);
  if (msg.method === "initialize" && !modern) {
    const want = msg.params?.protocolVersion;
    return reply({ protocolVersion: LEGACY.includes(want) ? want : LEGACY[0], capabilities: { tools: {} }, serverInfo: SERVER, instructions: INSTRUCTIONS });
  }
  if (msg.method === "ping" && !modern) return reply({});
  if (msg.method === "tools/list") return reply({ tools: TOOLS }, 3600000);
  if (msg.method !== "tools/call") return failure(id, -32601, "Method not found", modern ? 404 : 200);

  const { name, arguments: args = {} } = msg.params ?? {};
  if (!TOOLS.some((t) => t.name === name)) return failure(id, -32602, `Unknown tool: ${String(name).slice(0, 60)}`);
  if (!args || typeof args !== "object" || Array.isArray(args)) return failure(id, -32602, "arguments must be an object");
  try {
    const result = callTool(await loadPicks(env, request), name, args);
    if (env.DB) waitUntil(recordHit(env.DB, request).catch(() => {}));
    return reply({ content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result, isError: false });
  } catch (e) {
    if (e instanceof InputError) return reply({ content: [{ type: "text", text: e.message }], isError: true });
    console.error("mcp", name, e);
    return failure(id, -32603, "The benchmark data could not be loaded", 500);
  }
}

export const onRequest = (context) => handle(context.request, context.env, (p) => context.waitUntil(p));
