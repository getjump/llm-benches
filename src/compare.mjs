import { compare, findModel } from "./picks.mjs";

const COST = { usd_per_solved: "per solved task", usd_per_accepted_fix: "per accepted fix", list_price: "per 1M in + 3M out" };
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#x27;" };
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ESC[c]);
const money = (x) => (x == null ? "no price" : x >= 100 ? `$${Math.round(x).toLocaleString("en-US")}` : x >= 0.1 || x === 0 ? `$${x.toFixed(2)}` : `$${x.toFixed(4)}`);
const score = (unit, x) => (unit === "percent" ? `${x.toFixed(1)}%` : x.toFixed(unit === "f1" ? 3 : 1));

export function comparisonHtml(doc, a, b) {
  const kinds = Object.fromEntries(doc.tasks.map((t) => [t.id, t.cost_kind]));
  const { shared } = compare(doc, a, b);
  if (!shared.length) return '<p class="cmp-empty">No table on this site has results for both models. That is not a tie: the data to compare them is missing.</p>';
  const rows = shared.map((s) => {
    const cell = (r, win) =>
      `<td class="${win ? "win" : "text"}"><a href="${esc(r.source_url)}">${score(s.unit, r.score)}</a><span class="cmp-cost">${money(r.cost_usd)} ${COST[kinds[s.task]]}</span></td>`;
    const text = { unknown: "Unknown", tie: "Tie", a: `${s.a.model} is ahead`, b: `${s.b.model} is ahead` }[s.verdict];
    const gap = score(s.unit, Math.abs(s.difference)).replace("%", " points") + (s.margin95 == null ? "" : `, margin ${s.margin95.toFixed(1)}`);
    return (
      `<tr><th scope="row">${esc(s.name)}<span class="cmp-cost">${esc(s.benchmark)}, ${esc(s.measure.toLowerCase())}</span></th>` +
      `${cell(s.a, s.verdict === "a")}${cell(s.b, s.verdict === "b")}<td class="text"><b>${esc(text)}</b><span class="cmp-cost">difference ${gap}</span></td></tr>`
    );
  });
  return (
    `<div class="table-wrap"><table class="h2h cmp"><thead><tr><th scope="col">Kind of work</th><th scope="col">${esc(shared[0].a.model)}</th>` +
    `<th scope="col">${esc(shared[0].b.model)}</th><th scope="col">Result</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`
  );
}

async function start(form, out) {
  const res = await fetch("/api/v1/picks.json");
  if (!res.ok) throw new Error(`picks.json: ${res.status}`);
  const doc = await res.json();
  const draw = () => {
    const [a, b] = [form.elements.a.value, form.elements.b.value];
    out.innerHTML = a === b ? '<p class="cmp-empty">Choose two different models.</p>' : comparisonHtml(doc, a, b);
  };
  const query = new URLSearchParams(location.search);
  for (const key of ["a", "b"]) {
    const { model } = findModel(doc, query.get(key));
    if (model) form.elements[key].value = model.id;
  }
  if (query.has("a") || query.has("b")) draw();
  form.addEventListener("submit", (e) => e.preventDefault());
  form.addEventListener("change", () => {
    draw();
    history.replaceState(null, "", `?a=${encodeURIComponent(form.elements.a.value)}&b=${encodeURIComponent(form.elements.b.value)}`);
  });
}

const form = globalThis.document?.getElementById("compare");
if (form) {
  const out = document.getElementById("compare-out");
  start(form, out).catch(() => {
    out.innerHTML = '<p class="cmp-empty">The data did not load. Reload the page to try again.</p>';
  });
}
