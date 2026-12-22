const CLI = /^llm-benches-cli\/(\d{1,3}\.\d{1,3}\.\d{1,3})\b/;
const BOT = /bot|crawl|spider|slurp|preview|facebookexternalhit|headless|lighthouse|pingdom|uptime|monitor|scan/i;
const SCRIPT = /curl|wget|python|go-http|node|undici|axios|httpclient|java\/|okhttp|httpie|ruby|perl|php|deno|bun\/|libwww|reqwest|powershell/i;
const PAGE = /^\/(?:(?:models|compare|benchmarks|studies)\/(?:[a-z0-9][a-z0-9.-]{0,120}\/)?|(?:overall|roles|subscriptions|subscriptions\/opencode-go|decisions|pick|cost-per-task|data|changelog)\/)?$/;
const HITS_CAP = 20000;
const VIEWS_CAP = 20000;

export function clientOf(ua) {
  const m = CLI.exec(ua);
  if (m) return `cli/${m[1]}`;
  if (!ua) return "empty";
  if (/github-camo/i.test(ua)) return "camo";
  if (BOT.test(ua)) return "bot";
  if (SCRIPT.test(ua)) return "script";
  return "browser";
}

export function pagePath(v) {
  if (typeof v !== "string") return null;
  let p = v.split(/[?#]/)[0].slice(0, 200);
  if (p && !p.endsWith("/")) p += "/";
  return PAGE.test(p) ? p : null;
}

export function hostOf(v) {
  try {
    return new URL(String(v)).hostname.toLowerCase().slice(0, 100);
  } catch {
    return "";
  }
}

export const today = () => new Date().toISOString().slice(0, 10);

async function underCap(db, day, kind, cap) {
  const row = await db
    .prepare("INSERT INTO counters (day, kind, n) VALUES (?1, ?2, 1) ON CONFLICT(day, kind) DO UPDATE SET n = n + 1 RETURNING n")
    .bind(day, kind)
    .first();
  return (row?.n ?? 0) <= cap;
}

export async function recordHit(db, request) {
  const day = today();
  if (!(await underCap(db, day, "hits", HITS_CAP))) return;
  const path = new URL(request.url).pathname.slice(0, 160);
  await db
    .prepare("INSERT INTO hits (day, path, client, n) VALUES (?1, ?2, ?3, 1) ON CONFLICT(day, path, client) DO UPDATE SET n = n + 1")
    .bind(day, path, clientOf(request.headers.get("user-agent") || ""))
    .run();
}

export async function countHit(context) {
  const res = await context.next();
  const { request, env } = context;
  if (env.DB && request.method === "GET" && (res.status === 200 || res.status === 304)) {
    context.waitUntil(recordHit(env.DB, request).catch(() => {}));
  }
  return res;
}

function sameOrigin(request) {
  const site = request.headers.get("sec-fetch-site");
  if (site) return site === "same-origin";
  const origin = request.headers.get("origin");
  return !!origin && hostOf(origin) === new URL(request.url).hostname;
}

async function visitorId(db, request, day) {
  let row = await db.prepare("SELECT salt FROM salts WHERE day = ?1").bind(day).first();
  if (!row) {
    await db.prepare("INSERT OR IGNORE INTO salts (day, salt) VALUES (?1, ?2)").bind(day, crypto.randomUUID()).run();
    await db.prepare("DELETE FROM salts WHERE day < ?1").bind(day).run();
    row = await db.prepare("SELECT salt FROM salts WHERE day = ?1").bind(day).first();
  }
  const ip = request.headers.get("cf-connecting-ip") || "";
  const ua = request.headers.get("user-agent") || "";
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`${row.salt}|${ip}|${ua}`));
  return [...new Uint8Array(digest)].slice(0, 8).map((x) => x.toString(16).padStart(2, "0")).join("");
}

async function readBody(request, max = 2048) {
  if (Number(request.headers.get("content-length") || 0) > max) return null;
  const text = await request.text();
  if (text.length > max) return null;
  try {
    const b = JSON.parse(text);
    return b && typeof b === "object" && !Array.isArray(b) ? b : null;
  } catch {
    return null;
  }
}

export async function recordView({ request, env }) {
  const ua = request.headers.get("user-agent") || "";
  if (!env.DB || clientOf(ua) !== "browser" || !sameOrigin(request)) return;
  const b = await readBody(request);
  const path = b && pagePath(b.path);
  if (!path) return;
  const own = new URL(request.url).hostname;
  const ref = hostOf(b.ref);
  const ts = new Date().toISOString();
  const day = ts.slice(0, 10);
  if (!(await underCap(env.DB, day, "views", VIEWS_CAP))) return;
  const vid = await visitorId(env.DB, request, day);
  const country = typeof request.cf?.country === "string" ? request.cf.country.slice(0, 2) : null;
  await env.DB.prepare("INSERT INTO views (ts, day, path, ref_host, country, entry, vid) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)")
    .bind(ts, day, path, ref || null, country, ref !== own ? 1 : 0, vid)
    .run();
}
