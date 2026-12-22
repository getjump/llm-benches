(() => {
  document.documentElement.classList.add("js");
  const here = document.querySelector(".subnav [aria-current]");
  if (here) here.parentElement.scrollLeft = here.offsetLeft - (here.parentElement.clientWidth - here.offsetWidth) / 2;

  // PostHog web analytics, cookieless, through the e.getjump.me proxy (README, Analytics). Only the production
  // host loads it; events before the library arrives wait in a queue. The D1 counter at the end keeps running.
  let ph = null;
  let queue = [];
  const track = (name, props) => {
    if (ph) ph.capture(name, props);
    else if (queue) queue.push([name, props]);
  };
  if (location.hostname === "bench.getjump.me") {
    const loaded = new Promise((resolve) => {
      if (document.readyState === "complete") resolve();
      else addEventListener("load", resolve, { once: true });
    });
    loaded
      .then(() => import("/assets/posthog-1.457.11.js"))
      .then(({ default: posthog }) => {
        posthog.init("phc_tRUr4PfoicZzgMbvGNbivDuvyc2A2E39fxRQRiA3NFea", {
          api_host: "https://e.getjump.me",
          ui_host: "https://eu.posthog.com",
          cookieless_mode: "always",
          person_profiles: "never",
          mask_personal_data_properties: true,
          autocapture: false,
          capture_pageview: true,
          capture_pageleave: true,
          capture_dead_clicks: false,
          capture_exceptions: false,
          capture_performance: false,
          disable_session_recording: true,
          disable_surveys: true,
          disable_web_experiments: true,
          disable_product_tours: true,
          disable_conversations: true,
          advanced_disable_flags: true,
        });
        ph = posthog;
        queue.forEach(([name, props]) => ph.capture(name, props));
        queue = null;
      })
      .catch(() => { queue = null; });
  } else queue = null;
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest("a[href]");
    if (!a) return;
    const url = new URL(a.href, location.href);
    if (url.host === location.host || !/^https?:$/.test(url.protocol)) return;
    track("link_click", { kind: "outbound", target: url.host + url.pathname, text: a.textContent.trim().slice(0, 80) });
  });

  const tabs = [...document.querySelectorAll('[role="tab"][data-run]')];
  const panels = [...document.querySelectorAll('[role="tabpanel"][data-run]')];

  function selectRun(id, focus) {
    if (!panels.some((p) => p.dataset.run === id)) id = tabs[0] && tabs[0].dataset.run;
    tabs.forEach((t) => {
      const on = t.dataset.run === id;
      t.setAttribute("aria-selected", String(on));
      t.tabIndex = on ? 0 : -1;
      if (on && focus) t.focus();
    });
    panels.forEach((p) => { p.hidden = p.dataset.run !== id; });
  }

  tabs.forEach((t, i) => {
    t.addEventListener("click", () => {
      selectRun(t.dataset.run);
      history.replaceState(null, "", "#run=" + t.dataset.run);
      track("run_tab", { run: t.dataset.run });
    });
    t.addEventListener("keydown", (e) => {
      const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
      if (!d) return;
      e.preventDefault();
      const next = tabs[(i + d + tabs.length) % tabs.length];
      selectRun(next.dataset.run, true);
    });
  });
  const m = location.hash.match(/run=([\w-]+)/);
  selectRun(m ? m[1] : tabs[0] && tabs[0].dataset.run);

  document.querySelectorAll("table.results").forEach((table) => {
    const heads = [...table.tHead.rows[0].cells];
    heads.forEach((th, col) => {
      const btn = th.querySelector(".sort");
      if (!btn) return;
      btn.addEventListener("click", () => {
        const numeric = btn.dataset.type === "num";
        const cur = th.getAttribute("aria-sort");
        const dir = cur === "descending" ? "ascending" : cur === "ascending" ? "descending" : numeric ? "descending" : "ascending";
        heads.forEach((h) => h.removeAttribute("aria-sort"));
        th.setAttribute("aria-sort", dir);
        track("table_sort", { column: th.textContent.trim().slice(0, 40), dir });
        const body = table.tBodies[0];
        const rows = [...body.rows];
        const key = (r) => {
          const v = r.cells[col].dataset.v || "";
          return numeric ? parseFloat(v) : v;
        };
        rows.sort((a, b) => {
          const x = key(a), y = key(b);
          const c = numeric ? x - y : String(x).localeCompare(String(y));
          return dir === "ascending" ? c : -c;
        });
        rows.forEach((r) => body.appendChild(r));
      });
    });
  });

  const tip = document.querySelector(".tip");
  function row(label, value) {
    const d = document.createElement("div");
    d.className = "tip-row";
    const s = document.createElement("span");
    s.textContent = label;
    const b = document.createElement("b");
    b.textContent = value;
    d.append(s, b);
    return d;
  }
  function showTip(el, x, y) {
    let data;
    try { data = JSON.parse(el.dataset.tip || "{}"); } catch { return; }
    tip.replaceChildren();
    const n = document.createElement("div");
    n.className = "tip-name";
    n.textContent = data.t || "";
    tip.append(n, ...(data.r || []).map((p) => row(p[0], p[1])));
    tip.hidden = false;
    const w = tip.offsetWidth, h = tip.offsetHeight;
    let left = x + 14, top = y + 14;
    if (left + w > innerWidth - 8) left = x - w - 14;
    if (top + h > innerHeight - 8) top = y - h - 14;
    tip.style.left = Math.max(8, left) + "px";
    tip.style.top = Math.max(8, top) + "px";
  }
  function hideTip() { tip.hidden = true; }
  document.querySelectorAll(".chart-svg .hit[data-tip]").forEach((el) => {
    el.addEventListener("pointermove", (e) => showTip(el, e.clientX, e.clientY));
    el.addEventListener("pointerleave", hideTip);
    el.addEventListener("focus", () => {
      const r = el.getBoundingClientRect();
      showTip(el, r.right, r.top);
    });
    el.addEventListener("blur", hideTip);
  });

  document.querySelectorAll(".copy").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const src = btn.dataset.copyFrom ? document.getElementById(btn.dataset.copyFrom) : null;
      const text = src ? src.textContent : btn.dataset.copy;
      track("copy", { what: btn.dataset.copyFrom || "wallet" });
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "Copied";
        btn.classList.add("done");
      } catch {
        btn.textContent = "Select and copy";
      }
      setTimeout(() => { btn.textContent = "Copy"; btn.classList.remove("done"); }, 1600);
    });
  });

  const picker = document.getElementById("picker");
  if (picker) {
    const out = document.getElementById("picker-out");
    let models = null, pairs = null;
    const usd = (x) => "$" + (x >= 100 ? Math.round(x).toLocaleString("en-US") : x >= 10 ? x.toFixed(1) : x.toFixed(2));
    const pctf = (x) => Math.round(x * 100) + "%";
    const times = (r) => (r >= 10 ? r.toFixed(0) : r.toFixed(1)) + "x";
    const el = (tag, cls, text) => {
      const e = document.createElement(tag);
      if (cls) e.className = cls;
      if (text != null) e.textContent = text;
      return e;
    };
    const link = (text, href) => {
      const a = el("a", null, text);
      a.href = href;
      return a;
    };
    const pairUrl = (a, b) => {
      const [x, y] = [a, b].sort();
      return `/compare/${x}-vs-${y}/`;
    };
    function verdict(run, a, b) {
      const [x, y] = [a, b].sort();
      const p = ((pairs && pairs.runs[run]) || []).find((r) => r.a === x && r.b === y);
      if (!p || !p.verdict) return null;
      if (p.verdict === "tie") return "tie";
      return (p.verdict === "a") === (a === x) ? "ahead" : "behind";
    }
    function card(m, cls, kicker, alarm, note) {
      const c = el("div", "pick-card" + (cls ? " " + cls : ""));
      const h = el("h3");
      h.append(link(m.model, `/models/${m.id}/`));
      const s = el("div", "pick-stats");
      [
        ["F1", m.f1.toFixed(3)],
        ["Fixed", `${m.confirmed}/${m.positives}`],
        ["False alarms", `${m.false_positive}/${m.negatives}`],
        ["Per 1k tasks", usd(m.cost_per_1k_tasks_usd)],
      ].forEach(([k, v]) => {
        const sp = el("span", null, k + " ");
        sp.append(el("b", null, v));
        s.append(sp);
      });
      c.append(el("div", "pick-role", kicker), h, s);
      if (note) c.append(note);
      if (m.openrouter) {
        const p = el("p");
        p.append("OpenRouter: ", el("code", null, m.openrouter));
        c.append(p);
      }
      return c;
    }
    function render() {
      if (!models) return;
      const f = new FormData(picker);
      const run = f.get("run");
      const budget = parseFloat(f.get("budget"));
      const cap = parseFloat(f.get("fa"));
      const strict = f.get("strict") === "on";
      const alarm = (m) => {
        const v = strict ? (m.false_alarm_ci95 || [])[1] : m.false_alarm_rate;
        return v == null ? 0 : v;
      };
      const pool = models.filter((m) => m.run === run && m.complete && m.f1 > 0);
      const fits = pool
        .filter((m) => (isNaN(budget) || m.cost_per_1k_tasks_usd <= budget) && (isNaN(cap) || alarm(m) * 100 <= cap + 1e-9))
        .sort((a, b) => b.f1 - a.f1 || a.cost_per_1k_tasks_usd - b.cost_per_1k_tasks_usd);
      out.replaceChildren();
      if (!pool.length) {
        out.append(el("p", "fine", "No complete models in this run."));
        return;
      }
      if (!fits.length) {
        const cheap = pool.reduce((a, b) => (b.cost_per_1k_tasks_usd < a.cost_per_1k_tasks_usd ? b : a));
        const quiet = pool.reduce((a, b) => (alarm(b) < alarm(a) ? b : a));
        const c = el("div", "pick-card");
        c.append(
          el("h3", null, "Nothing fits"),
          el("p", null, `In this run the cheapest model costs ${usd(cheap.cost_per_1k_tasks_usd)} per 1,000 tasks and the lowest false-alarm rate is ${pctf(alarm(quiet))}${strict ? " at the upper end of its interval" : ""}. Raise the budget or the false-alarm cap.`)
        );
        out.append(c);
        return;
      }
      const best = fits[0];
      const bestNote = el("p", null, `${fits.length} of ${pool.length} complete models fit. False alarms ${pctf(alarm(best))}${strict ? " at the upper end of the 95% interval" : ""}.`);
      out.append(card(best, "main", "Best F1 within your limits", alarm, bestNote));
      const alt = fits
        .filter((m) => m !== best && m.cost_per_1k_tasks_usd < best.cost_per_1k_tasks_usd && verdict(run, m.id, best.id) === "tie")
        .sort((a, b) => a.cost_per_1k_tasks_usd - b.cost_per_1k_tasks_usd)[0];
      if (alt) {
        const p = el("p", null, `${times(best.cost_per_1k_tasks_usd / alt.cost_per_1k_tasks_usd)} cheaper than ${best.model}, and its F1 is not significantly lower. `);
        p.append(link("See the test", pairUrl(alt.id, best.id)));
        out.append(card(alt, "", "Cheaper, within noise", alarm, p));
      }
      const rest = fits.filter((m) => m !== best && m !== alt).slice(0, 5);
      if (rest.length) {
        const ul = el("ul", "pick-rest");
        rest.forEach((m) => {
          const li = el("li");
          li.append(link(m.model, `/models/${m.id}/`), ` F1 ${m.f1.toFixed(3)}, ${usd(m.cost_per_1k_tasks_usd)} per 1k tasks, ${pctf(alarm(m))} false alarms`);
          ul.append(li);
        });
        const c = el("div", "pick-card");
        c.append(el("div", "pick-role", "Also within your limits"), ul);
        out.append(c);
      }
    }
    Promise.all([
      fetch(picker.dataset.models).then((r) => r.json()),
      fetch(picker.dataset.pairs).then((r) => r.json()),
    ])
      .then(([m, p]) => {
        models = m.models;
        pairs = p;
        render();
      })
      .catch(() => out.replaceChildren(el("p", "fine", "Could not load the model data.")));
    picker.addEventListener("input", render);
    picker.addEventListener("change", render);
    let pickTimer;
    picker.addEventListener("change", () => {
      clearTimeout(pickTimer);
      pickTimer = setTimeout(() => {
        const f = new FormData(picker);
        track("budget_pick", { run: f.get("run"), budget: f.get("budget") || null, fa: f.get("fa"), strict: f.get("strict") === "on" });
      }, 1500);
    });
    picker.addEventListener("submit", (e) => e.preventDefault());
  }

  try {
    const body = JSON.stringify({ path: location.pathname, ref: document.referrer });
    const sent = navigator.sendBeacon && navigator.sendBeacon("/e", new Blob([body], { type: "application/json" }));
    if (!sent) fetch("/e", { method: "POST", body, keepalive: true, headers: { "content-type": "application/json" } }).catch(() => {});
  } catch (e) {}
})();
