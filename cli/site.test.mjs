import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { pagePath } from "../functions/_count.js";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PUBLIC = join(ROOT, "public");
const skip = !existsSync(join(PUBLIC, "index.html")) && "run build.py first";
const read = (path) => readFileSync(join(PUBLIC, path), "utf8");
const BASE = "https://bench.getjump.me";
const pages = skip ? [] : [...read("sitemap.xml").matchAll(/<loc>([^<]+)<\/loc>/g)].map((m) => new URL(m[1]).pathname);
const html = (path) => read(`${path}index.html`);
const meta = (doc, name) => doc.match(new RegExp(`<meta (?:property|name)="${name}" content="([^"]*)"`))?.[1];

test("each page has its own share image of 1200x630 with a versioned address", { skip }, () => {
  const seen = new Map();
  for (const path of pages) {
    const image = meta(html(path), "og:image");
    assert.match(image ?? "", /\/og\/[^?]+\.png\?v=[0-9a-f]{10}$/, path);
    const file = new URL(image).pathname;
    const png = readFileSync(join(PUBLIC, file));
    assert.deepEqual([png.readUInt32BE(16), png.readUInt32BE(20)], [1200, 630], file);
    assert.equal(seen.get(file), undefined, `${path} and ${seen.get(file)} share ${file}`);
    seen.set(file, path);
  }
});

test("titles and descriptions are unique and have a sane length", { skip }, () => {
  const titles = new Set();
  for (const path of pages) {
    const doc = html(path);
    const title = doc.match(/<title>([^<]*)<\/title>/)[1];
    const desc = meta(doc, "description");
    assert.ok(title.length >= 10 && title.length <= 75, `${path}: ${title}`);
    assert.ok(desc.length >= 50 && desc.length <= 200, `${path}: ${desc.length} ${desc}`);
    assert.ok(!titles.has(title), title);
    titles.add(title);
    assert.ok(doc.includes(`<link rel="canonical" href="${BASE}${path}">`), path);
    assert.equal((doc.match(/<h1[ >]/g) ?? []).length, 1, path);
  }
});

test("each page is in the menu, has a Markdown copy and no dead internal links", { skip }, () => {
  const redirects = existsSync(join(PUBLIC, "_redirects")) ? read("_redirects") : "";
  for (const path of pages) {
    const doc = html(path);
    assert.ok(/<nav class="subnav"[\s\S]*?aria-current/.test(doc), path);
    const md = path === "/" ? "index.md" : `${path.slice(1, -1)}.md`;
    assert.ok(doc.includes(`type="text/markdown" href="/${md}"`) || doc.includes(`type="text/markdown" href="${BASE}/${md}"`), path);
    assert.match(read(md), /^# .+\n\n.+\n\nSource: https:/, md);
    for (const [, href] of doc.matchAll(/<a [^>]*href="(\/[^"#?]*)/g)) {
      const target = href.endsWith("/") ? `${href}index.html` : href;
      assert.ok(existsSync(join(PUBLIC, decodeURIComponent(target))) || redirects.includes(href), `${path} -> ${href}`);
    }
    for (const [, id] of doc.matchAll(/<a [^>]*href="#([^"]+)"/g)) assert.ok(doc.includes(`id="${id}"`), `${path} -> #${id}`);
  }
});

test("the page counter accepts every page", { skip }, () => {
  for (const path of pages) assert.equal(pagePath(path), path);
});

test("OpenAPI and the API catalog point to files that exist", { skip }, () => {
  const api = JSON.parse(read("api/v1/openapi.json"));
  assert.ok(Object.keys(api.paths).length > 15);
  const ids = Object.values(api.paths).map((p) => p.get.operationId);
  assert.equal(new Set(ids).size, ids.length);
  for (const [path, { get }] of Object.entries(api.paths)) {
    if (get.parameters) assert.ok(readdirSync(join(PUBLIC, dirname(path.split("{")[0] + "x"))).length > 0, path);
    else assert.ok(existsSync(join(PUBLIC, path)), path);
  }
  const catalog = JSON.parse(read(".well-known/api-catalog"));
  assert.equal(catalog.linkset[0]["service-desc"][0].href, `${BASE}/api/v1/openapi.json`);
});

test("the home page names the same coding model as the roles file", { skip }, () => {
  const top = JSON.parse(read("api/v1/presets/roles.json")).rankings.coding.candidates[0];
  const row = html("/").match(/job-name">Write code[\s\S]*?<\/tr>/)[0];
  assert.ok(row.includes(top.openrouter), top.openrouter);
});

test("the home page, roles.json and picks.json agree on coding", { skip }, () => {
  const { rankings } = JSON.parse(read("api/v1/presets/roles.json"));
  const task = JSON.parse(read("api/v1/picks.json")).tasks.find((x) => x.id === "coding-agent");
  assert.equal(rankings.coding.candidates[0].id, task.best);
  assert.equal(rankings.coding_value.candidates[0].id, task.cheapest_tied);
  const row = html("/").match(/job-name">Write code[\s\S]*?<\/tr>/)[0];
  assert.ok(row.includes(rankings.coding_value.candidates[0].openrouter));
});

test("a security result is never passed on to a model we did not run", { skip }, () => {
  const { models } = JSON.parse(read("api/v1/overall.json"));
  assert.deepEqual(models.filter((m) => m.scores.secfix?.carried_from).map((m) => m.model), []);
});

test("the /*.md header rule leaves the type to Cloudflare, so a missing page is not labelled as Markdown", { skip }, () => {
  const rule = read("_headers").split("\n\n").find((block) => block.startsWith("/*.md\n"));
  assert.ok(rule);
  assert.doesNotMatch(rule, /content-type/i);
});
