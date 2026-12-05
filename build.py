#!/usr/bin/env python3
import bisect
import hashlib
import html
import json
import csv
import io
import math
import random
import re
import shutil
import subprocess
import urllib.parse
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from string import Template

try:
    import segno
except ImportError:
    segno = None

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SRC = ROOT / "src"
OUT = ROOT / "public"
API = "/api/v1"
SCHEMA = 1
BOOT = {}
RSVG = shutil.which("rsvg-convert")
OG_CACHE = ROOT / ".cache" / "og"

ROLE_RULES = {
    "quality": "Highest F1 among models that completed every task.",
    "top_tier": "Cheapest complete model whose F1 is not significantly below the best (bootstrap test over resampled cases, 95%).",
    "value": "Highest F1 per dollar on the Pareto frontier, among models with F1 of at least 50% of the best.",
    "budget": "Cheapest Pareto-frontier model with F1 of at least 25% of the best.",
    "precision": "Highest precision among complete models with recall of at least 0.3: fewest false alarms per claim.",
    "detector": "Most detector rules that generalize to held-out files; ties go to more clean rules, then lower cost.",
}
ROLE_LABELS = {
    "quality": "Best quality",
    "top_tier": "Cheapest top tier",
    "value": "Best value",
    "budget": "Budget",
    "precision": "Fewest false alarms",
    "detector": "Detector author",
}
ROLE_ORDER = ["quality", "top_tier", "value", "budget", "precision", "detector"]
ARM_ORDER = ["main", "premium", "supplemental", "blind"]
SCOPE = (
    "Picks come from this benchmark only: security bug fixing and detector writing, thinking off, "
    "routed through OpenRouter. They are not a general coding ranking."
)


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


VENDOR_FORMERLY = {"SpaceXSI": "xAI"}


def vlabel(vendor):
    old = VENDOR_FORMERLY.get(vendor or "")
    return f"{vendor} ({old})" if old else (vendor or "")


def f1(m):
    return m["recon"]["f1"] or 0.0


def cost(m):
    return m["cost"]["total_usd"] or 0.0


def per_1k(m):
    return (m["cost"]["per_task_usd"] or 0.0) * 1000


def fmt_usd(x, digits=None):
    if x is None:
        return "-"
    if digits is None:
        digits = 2 if x >= 1 else 3
    return f"${x:,.{digits}f}"


def fmt_k(x):
    if x >= 100:
        return f"${x:,.0f}"
    if x >= 10:
        return f"${x:.1f}"
    return f"${x:.2f}"


def fmt_tick(v):
    return f"${v:g}"


def fmt_pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def fmt_f(x, n=3):
    return "-" if x is None else f"{x:.{n}f}"


def wilson(k, n, z=1.96):
    if not n:
        return [None, None]
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)]


def f1_samples(arm_id, m, reps=4000):
    r = m["recon"]
    tp, unc, wc, fp = r["confirmed"], r["unconfirmed"], r["wrong_class"], r["false_positive"]
    na_pos = r["positives"] - tp - unc - wc - r["missed"]
    na_neg = r["negatives"] - fp - r["true_negative"]
    if na_pos < 0 or na_neg < 0 or na_pos + na_neg != r["no_answer"] or not r["positives"]:
        return None
    if not tp:
        return [0.0] * reps
    pos = ["tp"] * tp + ["claim"] * (unc + wc) + ["quiet"] * (r["missed"] + na_pos)
    neg = ["fp"] * fp + ["quiet"] * (r["true_negative"] + na_neg)
    rng = random.Random(f"{arm_id}:{m['id']}")
    out = []
    for _ in range(reps):
        p = rng.choices(pos, k=len(pos))
        n = rng.choices(neg, k=len(neg)) if neg else []
        t = p.count("tp")
        claimed = t + p.count("claim") + n.count("fp")
        out.append(2 * t / (claimed + len(pos)))
    return out


def pct(vals, q):
    s = sorted(vals)
    return round(s[min(len(s) - 1, int(q * len(s)))], 4)


def derive(arm_id, m):
    r = m["recon"]
    verdict_tp = r["confirmed"] + r["unconfirmed"]
    pos = r["positives"] or 0
    d = {
        "f1_ci95": [pct(m["_boot"], 0.025), pct(m["_boot"], 0.975)] if m["_boot"] and r["confirmed"] else None,
        "false_alarm_rate": round(r["false_positive"] / r["negatives"], 4) if r["negatives"] else None,
        "false_alarm_ci95": wilson(r["false_positive"], r["negatives"]),
        "verdict_only": {
            "recall": round(verdict_tp / pos, 4) if pos else None,
            "precision": round(verdict_tp / r["claimed"], 4) if r["claimed"] else None,
            "f1": round(2 * verdict_tp / (r["claimed"] + pos), 4) if pos else None,
        },
        "cost_per_accepted_fix_usd": m["cost"]["per_confirmed_usd"],
        "seed_agreement": None,
        "tied_with_best": False,
    }
    s = m.get("stability")
    if s and s["pairs"]:
        d["seed_agreement"] = round(s["same_outcome"] / s["pairs"], 4)
    return d


def pareto(models):
    pts = sorted(
        (m for m in models if m["complete"] and f1(m) > 0),
        key=lambda m: (per_1k(m), -f1(m)),
    )
    front, best = [], -1.0
    for m in pts:
        if f1(m) > best:
            front.append(m)
            best = f1(m)
    return front


def pick_roles(arm, front):
    complete = [m for m in arm["models"] if m["complete"]]
    if not complete:
        return {}
    best = max(complete, key=lambda m: (f1(m), -cost(m)))
    top = f1(best)
    roles = {"quality": best}
    cands = [m for m in front if f1(m) >= 0.5 * top]
    if cands:
        roles["value"] = max(cands, key=lambda m: f1(m) / max(cost(m), 1e-9))
    cands = [m for m in front if f1(m) >= 0.25 * top]
    if cands:
        roles["budget"] = min(cands, key=cost)
    cands = [m for m in complete if (m["recon"]["recall"] or 0) >= 0.3]
    if cands:
        roles["precision"] = max(cands, key=lambda m: (m["recon"]["precision"] or 0, f1(m), -cost(m)))
    det = [m for m in complete if m["instrument"]]
    if det:
        roles["detector"] = max(
            det,
            key=lambda m: (m["instrument"]["generalized"], m["instrument"]["clean_rules"], -cost(m)),
        )
    return roles


def analyze(bench):
    for arm in bench["arms"]:
        front = pareto(arm["models"])
        ids = {m["id"] for m in front}
        for m in arm["models"]:
            m["pareto"] = m["id"] in ids
            m["_boot"] = f1_samples(arm["id"], m)
            m["derived"] = derive(arm["id"], m)
        arm["pareto_ids"] = [m["id"] for m in front]
        arm["roles"] = pick_roles(arm, front)
        lead = arm["roles"].get("quality")
        if lead and lead["_boot"]:
            for m in arm["models"]:
                if m is lead or not m["complete"] or not m["_boot"]:
                    continue
                diff = [a - b for a, b in zip(lead["_boot"], m["_boot"])]
                m["derived"]["tied_with_best"] = pct(diff, 0.025) <= 0
            tier = [lead] + [m for m in arm["models"] if m["derived"]["tied_with_best"]]
            arm["roles"]["top_tier"] = min(tier, key=lambda m: (cost(m), -f1(m)))
        for m in arm["models"]:
            BOOT[(bench["id"], arm["id"], m["id"])] = m.pop("_boot", None)
        arm["models"].sort(key=lambda m: (not m["complete"], -f1(m), cost(m)))
    bench["arms"].sort(key=lambda a: ARM_ORDER.index(a["id"]) if a["id"] in ARM_ORDER else 99)
    return bench


def role_entry(m, role):
    out = {
        "model": m["name"],
        "id": m["id"],
        "openrouter": m["openrouter"],
        "f1": m["recon"]["f1"],
        "precision": m["recon"]["precision"],
        "recall": m["recon"]["recall"],
        "cost_usd": m["cost"]["total_usd"],
        "cost_per_1k_tasks_usd": round(per_1k(m), 2),
    }
    if role == "detector" and m["instrument"]:
        out["generalized_rules"] = m["instrument"]["generalized"]
        out["instrument_classes"] = m["instrument"]["classes"]
    return out


def presets(bench):
    arms = {a["id"]: a for a in bench["arms"]}
    main = arms.get("main", {}).get("roles", {})
    prem = arms.get("premium", {}).get("roles", {})

    def ref(m):
        return f"openrouter/{m['openrouter']}" if m and m.get("openrouter") else None

    roles = {
        "default": ref(main.get("quality")),
        "impl": ref(main.get("quality")),
        "smol": ref(main.get("budget")),
        "slow": ref(prem.get("quality")),
        "plan": ref(prem.get("quality")),
    }
    roles = {k: v for k, v in roles.items() if v}
    sources = {
        "default": "main.quality",
        "impl": "main.quality",
        "smol": "main.budget",
        "slow": "premium.quality",
        "plan": "premium.quality",
    }
    omp_yaml = "modelRoles:\n" + "".join(f"  {k}: {v}\n" for k, v in roles.items())
    opencode = {"model": roles.get("default")}
    if roles.get("plan"):
        opencode["agents"] = {"plan": {"model": roles["plan"]}}
    return {
        "note": "Role values are OpenRouter model references. Review before use: each role is filled from one run's pick, and runs are not directly comparable.",
        "omp": {"modelRoles": roles, "sources": {k: sources[k] for k in roles}, "yaml": omp_yaml},
        "opencode": opencode,
    }


def api_payloads(bench, site, generated):
    base = site["url"].rstrip("/")
    bid = bench["id"]
    arms_public = []
    for a in bench["arms"]:
        arm = {k: v for k, v in a.items() if k not in ("roles", "pareto_ids")}
        arm["pareto"] = a["pareto_ids"]
        arm["picks"] = {r: role_entry(m, r) for r, m in a["roles"].items()}
        arms_public.append(arm)
    full = {k: v for k, v in bench.items() if k != "arms"}
    full.update({"schema": SCHEMA, "generated_at": generated, "arms": arms_public})

    models_flat = []
    for a in bench["arms"]:
        for m in a["models"]:
            models_flat.append({
                "benchmark": bid,
                "run": a["id"],
                "model": m["name"],
                "id": m["id"],
                "vendor": m["vendor"],
                "openrouter": m["openrouter"],
                "complete": m["complete"],
                "flags": m["flags"],
                "pareto": m["pareto"],
                "f1": m["recon"]["f1"],
                "precision": m["recon"]["precision"],
                "recall": m["recon"]["recall"],
                "recall_ci95": m["recon"]["recall_ci95"],
                "f1_ci95": m["derived"]["f1_ci95"],
                "tied_with_best": m["derived"]["tied_with_best"],
                "verdict_only_f1": m["derived"]["verdict_only"]["f1"],
                "confirmed": m["recon"]["confirmed"],
                "positives": m["recon"]["positives"],
                "false_positive": m["recon"]["false_positive"],
                "negatives": m["recon"]["negatives"],
                "false_alarm_rate": m["derived"]["false_alarm_rate"],
                "false_alarm_ci95": m["derived"]["false_alarm_ci95"],
                "seed_agreement": m["derived"]["seed_agreement"],
                "generalized_rules": m["instrument"]["generalized"] if m["instrument"] else None,
                "instrument_classes": m["instrument"]["classes"] if m["instrument"] else None,
                "cost_usd": m["cost"]["total_usd"],
                "cost_per_1k_tasks_usd": round(per_1k(m), 2),
                "cost_per_accepted_fix_usd": m["derived"]["cost_per_accepted_fix_usd"],
                "latency_p50_s": m["latency_s"]["p50"],
                "latency_p95_s": m["latency_s"]["p95"],
                "invalid_output_rate": m["reliability"]["invalid_output_rate"],
            })

    pareto_doc = {
        "schema": SCHEMA,
        "generated_at": generated,
        "benchmark": bid,
        "objective": {"maximize": "f1", "minimize": "cost_per_1k_tasks_usd"},
        "eligibility": "Models that completed every task with F1 > 0. Runs are separate frontiers.",
        "runs": {
            a["id"]: [
                {"model": m["name"], "id": m["id"], "openrouter": m["openrouter"], "f1": m["recon"]["f1"],
                 "cost_per_1k_tasks_usd": round(per_1k(m), 2), "cost_usd": m["cost"]["total_usd"]}
                for m in sorted((x for x in a["models"] if x["pareto"]), key=per_1k)
            ]
            for a in bench["arms"]
        },
    }

    recommend = {
        "schema": SCHEMA,
        "generated_at": generated,
        "benchmark": bid,
        "scope": SCOPE,
        "rules": ROLE_RULES,
        "runs": {a["id"]: {r: role_entry(m, r) for r, m in a["roles"].items()} for a in bench["arms"]},
        "top_tier": {
            a["id"]: sorted(
                [a["roles"]["quality"]["id"]] + [m["id"] for m in a["models"] if m["derived"]["tied_with_best"]]
            )
            for a in bench["arms"] if a["roles"].get("quality")
        },
        "presets": presets(bench),
    }

    index = {
        "schema": SCHEMA,
        "generated_at": generated,
        "site": base,
        "benchmarks": [{
            "id": bid,
            "title": bench["title"],
            "date": bench["date"],
            "runs": [a["id"] for a in bench["arms"]],
            "data": f"{base}{API}/benchmarks/{bid}.json",
        }],
        "endpoints": {
            "models": f"{base}{API}/models.json",
            "models_csv": f"{base}{API}/models.csv",
            "pareto": f"{base}{API}/pareto.json",
            "recommend": f"{base}{API}/recommend.json",
            "omp_preset": f"{base}{API}/presets/omp-model-roles.yml",
            "opencode_preset": f"{base}{API}/presets/opencode.json",
        },
        "ids": "openrouter fields are OpenRouter model slugs; omp and opencode presets prefix them with openrouter/.",
        "license": "CC BY 4.0",
        "source": site["source"],
        "code_license": "MIT",
    }
    return {
        "index.json": index,
        f"benchmarks/{bid}.json": full,
        "models.json": {"schema": SCHEMA, "generated_at": generated, "models": models_flat},
        "pareto.json": pareto_doc,
        "recommend.json": recommend,
    }


CSV_COLS = [
    "benchmark", "run", "model", "vendor", "openrouter", "complete", "pareto", "tied_with_best",
    "f1", "f1_ci95_lo", "f1_ci95_hi", "precision", "recall", "recall_ci95_lo", "recall_ci95_hi",
    "verdict_only_f1", "confirmed", "positives", "false_positive", "negatives", "false_alarm_rate",
    "seed_agreement", "generalized_rules", "instrument_classes", "cost_usd", "cost_per_1k_tasks_usd",
    "cost_per_accepted_fix_usd", "latency_p50_s", "latency_p95_s", "invalid_output_rate",
]


def models_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_COLS)
    for r in rows:
        flat = dict(r)
        for key in ("f1_ci95", "recall_ci95"):
            lo, hi = r.get(key) or [None, None]
            flat[key + "_lo"], flat[key + "_hi"] = lo, hi
        w.writerow(["" if flat.get(c) is None else flat.get(c) for c in CSV_COLS])
    return buf.getvalue()


def nice_log_ticks(lo, hi):
    ticks = []
    e = math.floor(math.log10(lo))
    while 10 ** e <= hi * 1.0001:
        for m in (1, 2, 5):
            v = m * 10 ** e
            if lo * 0.9999 <= v <= hi * 1.0001:
                ticks.append(v)
        e += 1
    if len(ticks) > 7:
        ticks = [t for t in ticks if f"{t:g}".lstrip("0.").startswith("1")] or ticks
    return ticks


def tip_attr(title, rows):
    return 'data-tip="' + esc(json.dumps({"t": title, "r": rows}, ensure_ascii=True)) + '"'


def place_labels(pts, pos, strong, bounds):
    x_min, y_min, x_max, y_max = bounds
    dots = {m["id"]: pos(m) for m in pts}
    taken = []

    def hits(box, own):
        for i, (cx, cy) in dots.items():
            if i != own and box[0] < cx + 6 and box[2] > cx - 6 and box[1] < cy + 6 and box[3] > cy - 6:
                return True
        return any(box[0] < o[2] and box[2] > o[0] and box[1] < o[3] and box[3] > o[1] for o in taken)

    out = []
    for m in sorted(pts, key=lambda m: (not strong(m), dots[m["id"]][1])):
        cx, cy = dots[m["id"]]
        bold = strong(m)
        w = len(m["name"]) * (7.0 if bold else 6.3)
        h = 12
        for tx, ty, anchor in (
            (cx + 9, cy - 7, "start"),
            (cx + 9, cy + 15, "start"),
            (cx - 9, cy - 7, "end"),
            (cx - 9, cy + 15, "end"),
            (cx, cy - 11, "middle"),
            (cx, cy + 20, "middle"),
            (cx + 9, cy - 21, "start"),
            (cx + 9, cy + 29, "start"),
            (cx - 9, cy - 21, "end"),
            (cx - 9, cy + 29, "end"),
        ):
            x0 = tx if anchor == "start" else tx - w if anchor == "end" else tx - w / 2
            box = (x0, ty - h + 2, x0 + w, ty + 3)
            if box[0] < x_min or box[2] > x_max or box[1] < y_min - 8 or box[3] > y_max:
                continue
            if hits(box, m["id"]):
                continue
            taken.append(box)
            cls = "pt-label" if bold else "pt-label pt-label-dom"
            out.append(f'<text class="{cls}" x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}">{esc(m["name"])}</text>')
            break
    return out


def fmt_ci(ci, n=2):
    if not ci or ci[0] is None:
        return "-"
    return f"{ci[0]:.{n}f}-{ci[1]:.{n}f}"


def model_tip(m, extra=()):
    r, d = m["recon"], m["derived"]
    rows = [
        ["F1", f'{fmt_f(r["f1"])}  ({fmt_ci(d["f1_ci95"])})'],
        ["Fixed", f'{r["confirmed"]}/{r["positives"]}'],
        ["False alarms", f'{r["false_positive"]}/{r["negatives"]}'],
        ["Per 1k tasks", fmt_k(per_1k(m))],
        ["Run total", fmt_usd(cost(m))],
    ]
    rows.extend(extra)
    return rows


def svg_open(cid, W, H, title, cls="chart-svg"):
    return [f'<svg class="{cls}" viewBox="0 0 {W} {H}" role="img" aria-labelledby="{cid}-t">', f'<title id="{cid}-t">{esc(title)}</title>']


def render_chart(arm):
    pts = [m for m in arm["models"] if m["complete"] and per_1k(m) > 0]
    if not pts:
        return ""
    W, H = 720, 360
    ml, mr, mt, mb = 52, 28, 18, 46
    xs = [per_1k(m) for m in pts]
    lo, hi = min(xs) / 1.6, max(xs) * 1.6
    tops = [max(f1(m), (m["derived"]["f1_ci95"] or [0, 0])[1]) for m in pts]
    ymax = min(1.0, max(0.5, math.ceil((max(tops) + 0.02) * 10) / 10))
    pw, ph = W - ml - mr, H - mt - mb

    def X(v):
        return ml + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * pw

    def Y(v):
        return mt + ph - min(v, ymax) / ymax * ph

    cid = f'ct-{arm["id"]}'
    out = svg_open(cid, W, H, f'F1 against cost per 1,000 tasks, {arm["label"]} run')
    y = 0.0
    while y <= ymax + 1e-9:
        yy = Y(y)
        out.append(f'<line class="{"axis" if y == 0 else "grid"}" x1="{ml}" x2="{W - mr}" y1="{yy:.1f}" y2="{yy:.1f}"/>')
        out.append(f'<text class="tick" x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end">{y:.1f}</text>')
        y = round(y + 0.1, 10)
    for t in nice_log_ticks(lo, hi):
        xx = X(t)
        out.append(f'<line class="grid" x1="{xx:.1f}" x2="{xx:.1f}" y1="{mt}" y2="{mt + ph}"/>')
        out.append(f'<text class="tick" x="{xx:.1f}" y="{mt + ph + 18}" text-anchor="middle">{esc(fmt_tick(t))}</text>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 6}" text-anchor="middle">Cost per 1,000 tasks, log scale (provider-billed USD)</text>')
    out.append(f'<text class="axis-label" x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">F1</text>')
    for m in pts:
        ci = m["derived"]["f1_ci95"]
        if ci:
            cx = X(per_1k(m))
            out.append(f'<line class="ci" x1="{cx:.1f}" x2="{cx:.1f}" y1="{Y(ci[0]):.1f}" y2="{Y(ci[1]):.1f}"/>')
    front = sorted((m for m in pts if m.get("pareto")), key=per_1k)
    if len(front) > 1:
        path = " ".join(f"{X(per_1k(m)):.1f},{Y(f1(m)):.1f}" for m in front)
        out.append(f'<polyline class="frontier" points="{path}"/>')
    for m in sorted(pts, key=lambda m: m.get("pareto", False)):
        cls = "pt pt-front" if m.get("pareto") else "pt pt-dom"
        out.append(f'<circle class="{cls}" cx="{X(per_1k(m)):.1f}" cy="{Y(f1(m)):.1f}" r="5"/>')
    out.extend(place_labels(pts, lambda m: (X(per_1k(m)), Y(f1(m))), lambda m: m.get("pareto"), (ml, mt, W - 4, mt + ph)))
    for m in pts:
        r = m["recon"]
        title = m["name"] + ("  -  Pareto" if m.get("pareto") else "")
        label = f'{m["name"]}: F1 {fmt_f(r["f1"])}, {fmt_k(per_1k(m))} per 1,000 tasks'
        out.append(f'<circle class="hit" cx="{X(per_1k(m)):.1f}" cy="{Y(f1(m)):.1f}" r="13" tabindex="0" aria-label="{esc(label)}" {tip_attr(title, model_tip(m))}/>')
    out.append("</svg>")
    return "\n".join(out)


def alarm_front(pts):
    front, best = [], -1.0
    for m in sorted(pts, key=lambda m: (m["derived"]["false_alarm_rate"], -(m["recon"]["recall"] or 0))):
        rec = m["recon"]["recall"] or 0
        if rec > best:
            front.append(m)
            best = rec
    return {m["id"] for m in front}


def render_alarm_chart(arm):
    pts = [m for m in arm["models"] if m["complete"] and m["recon"]["negatives"]]
    if not pts:
        return ""
    W, H = 720, 340
    ml, mr, mt, mb = 52, 28, 18, 46
    fa = lambda m: m["derived"]["false_alarm_rate"]
    rc = lambda m: m["recon"]["recall"] or 0
    xmax = min(1.0, math.ceil((max(fa(m) for m in pts) + 0.12) * 10) / 10)
    ymax = min(1.0, math.ceil((max(rc(m) for m in pts) + 0.12) * 10) / 10)
    pw, ph = W - ml - mr, H - mt - mb
    X = lambda v: ml + min(v, xmax) / xmax * pw
    Y = lambda v: mt + ph - min(v, ymax) / ymax * ph
    good = alarm_front([m for m in pts if rc(m) > 0])
    cid = f'ca-{arm["id"]}'
    out = svg_open(cid, W, H, f'Recall against false-alarm rate on already-fixed controls, {arm["label"]} run')
    v = 0.0
    while v <= ymax + 1e-9:
        out.append(f'<line class="{"axis" if v == 0 else "grid"}" x1="{ml}" x2="{W - mr}" y1="{Y(v):.1f}" y2="{Y(v):.1f}"/>')
        out.append(f'<text class="tick" x="{ml - 8}" y="{Y(v) + 4:.1f}" text-anchor="end">{v * 100:.0f}%</text>')
        v = round(v + 0.1, 10)
    v = 0.0
    while v <= xmax + 1e-9:
        if v > 0:
            out.append(f'<line class="grid" x1="{X(v):.1f}" x2="{X(v):.1f}" y1="{mt}" y2="{mt + ph}"/>')
        out.append(f'<text class="tick" x="{X(v):.1f}" y="{mt + ph + 18}" text-anchor="middle">{v * 100:.0f}%</text>')
        v = round(v + 0.1, 10)
    out.append(f'<line class="axis" x1="{ml}" x2="{ml}" y1="{mt}" y2="{mt + ph}"/>')
    out.append(f'<text class="corner" x="{ml + 10}" y="{mt + 14}">Better: more fixes, fewer false alarms</text>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 6}" text-anchor="middle">False alarms on already-fixed controls (share of controls)</text>')
    out.append(f'<text class="axis-label" x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">Bugs fixed (recall)</text>')
    for m in pts:
        cx, cy = X(fa(m)), Y(rc(m))
        a, b = m["derived"]["false_alarm_ci95"]
        c, d = m["recon"]["recall_ci95"]
        if a is not None:
            out.append(f'<line class="ci" x1="{X(a):.1f}" x2="{X(b):.1f}" y1="{cy:.1f}" y2="{cy:.1f}"/>')
        if c is not None:
            out.append(f'<line class="ci" x1="{cx:.1f}" x2="{cx:.1f}" y1="{Y(c):.1f}" y2="{Y(d):.1f}"/>')
    for m in sorted(pts, key=lambda m: m["id"] in good):
        cls = "pt pt-front" if m["id"] in good else "pt pt-dom"
        out.append(f'<circle class="{cls}" cx="{X(fa(m)):.1f}" cy="{Y(rc(m)):.1f}" r="5"/>')
    out.extend(place_labels(pts, lambda m: (X(fa(m)), Y(rc(m))), lambda m: m["id"] in good, (ml, mt + 18, W - 4, mt + ph)))
    for m in pts:
        r, dv = m["recon"], m["derived"]
        rows = [
            ["Fixed", f'{r["confirmed"]}/{r["positives"]}  ({fmt_ci(r["recall_ci95"])})'],
            ["False alarms", f'{r["false_positive"]}/{r["negatives"]}  ({fmt_ci(dv["false_alarm_ci95"])})'],
            ["Precision", fmt_f(r["precision"], 2)],
            ["F1", fmt_f(r["f1"])],
        ]
        label = f'{m["name"]}: fixed {r["confirmed"]} of {r["positives"]}, {r["false_positive"]} false alarms on {r["negatives"]} controls'
        out.append(f'<circle class="hit" cx="{X(fa(m)):.1f}" cy="{Y(rc(m)):.1f}" r="13" tabindex="0" aria-label="{esc(label)}" {tip_attr(m["name"], rows)}/>')
    out.append("</svg>")
    return "\n".join(out)


ROW_W, ROW_L, ROW_H, ROW_T, ROW_B = 600, 150, 28, 10, 40


def row_frame(cid, title, n, right, xmax, ticks, tick_fmt, axis_label, log=None):
    W, H = ROW_W, ROW_T + n * ROW_H + ROW_B
    x0, x1 = ROW_L, ROW_W - right
    if log:
        lo, hi = log
        X = lambda v: x0 + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (x1 - x0)
    else:
        X = lambda v: x0 + max(0.0, min(v, xmax)) / xmax * (x1 - x0)
    out = svg_open(cid, W, H, title, "chart-svg rows-svg")
    base = ROW_T + n * ROW_H
    for t in ticks:
        out.append(f'<line class="grid" x1="{X(t):.1f}" x2="{X(t):.1f}" y1="{ROW_T}" y2="{base}"/>')
        out.append(f'<text class="tick" x="{X(t):.1f}" y="{base + 16}" text-anchor="middle">{esc(tick_fmt(t))}</text>')
    out.append(f'<text class="axis-label" x="{(x0 + x1) / 2:.1f}" y="{H - 4}" text-anchor="middle">{esc(axis_label)}</text>')
    return out, X, x0, x1


def row_y(i):
    return ROW_T + i * ROW_H + ROW_H / 2


def row_hit(i, x1, label, title, rows):
    y = ROW_T + i * ROW_H
    return f'<rect class="hit hit-row" x="0" y="{y}" width="{ROW_W}" height="{ROW_H}" tabindex="0" aria-label="{esc(label)}" {tip_attr(title, rows)}/>'


def render_dumbbell(cid, title, rows, axis_label, right_heads=None):
    right = 104 if right_heads else 24
    ticks = [0, 0.25, 0.5, 0.75, 1.0]
    out, X, x0, x1 = row_frame(cid, title, len(rows), right, 1.0, ticks, lambda t: f"{t * 100:.0f}%" if "%" in axis_label else f"{t:g}", axis_label)
    if right_heads:
        for k, h in enumerate(right_heads):
            out.append(f'<text class="col-head" x="{x1 + 30 + k * 44}" y="{ROW_T - 1}" text-anchor="middle">{esc(h)}</text>')
    for i, r in enumerate(rows):
        y = row_y(i)
        out.append(f'<text class="row-label" x="{x0 - 12}" y="{y + 4:.1f}" text-anchor="end">{esc(r["name"])}</text>')
        a, b = r["a"], r["b"]
        if a is not None and b is not None:
            out.append(f'<line class="db-line" x1="{X(a):.1f}" x2="{X(b):.1f}" y1="{y:.1f}" y2="{y:.1f}"/>')
        if a is not None:
            out.append(f'<circle class="db-a" cx="{X(a):.1f}" cy="{y:.1f}" r="5"/>')
        if b is not None:
            out.append(f'<circle class="db-b" cx="{X(b):.1f}" cy="{y:.1f}" r="5.5"/>')
        for k, txt in enumerate(r.get("right") or []):
            out.append(f'<text class="row-val{" row-val-strong" if k == len(r["right"]) - 1 else ""}" x="{x1 + 30 + k * 44}" y="{y + 4:.1f}" text-anchor="middle">{esc(txt)}</text>')
        out.append(row_hit(i, x1, r["label"], r["name"], r["tip"]))
    out.append("</svg>")
    return "\n".join(out)


def render_hbars(cid, title, rows, xmax, ticks, tick_fmt, axis_label):
    out, X, x0, x1 = row_frame(cid, title, len(rows), 110, xmax, ticks, tick_fmt, axis_label)
    for i, r in enumerate(rows):
        y = row_y(i)
        muted = r.get("muted")
        out.append(f'<text class="row-label{" row-label-muted" if muted else ""}" x="{x0 - 12}" y="{y + 4:.1f}" text-anchor="end">{esc(r["name"])}</text>')
        w = X(r["value"]) - x0
        if w > 0.5:
            out.append(f'<rect class="hbar{" hbar-dom" if muted or not r.get("strong", True) else ""}" x="{x0}" y="{y - 6:.1f}" width="{w:.1f}" height="12" rx="3"/>')
        out.append(f'<line class="axis" x1="{x0}" x2="{x0}" y1="{y - 9:.1f}" y2="{y + 9:.1f}"/>')
        out.append(f'<text class="row-val" x="{max(X(r["value"]), x0) + 8:.1f}" y="{y + 4:.1f}">{esc(r["text"])}</text>')
        out.append(row_hit(i, x1, r["label"], r["name"], r["tip"]))
    out.append("</svg>")
    return "\n".join(out)


def render_logdots(cid, title, rows, axis_label):
    vals = [r["value"] for r in rows if r["value"]]
    lo, hi = min(vals) / 1.5, max(vals) * 1.5
    ticks = nice_log_ticks(lo, hi)
    out, X, x0, x1 = row_frame(cid, title, len(rows), 90, None, [], str, axis_label, log=(lo, hi))
    base = ROW_T + len(rows) * ROW_H
    for t in ticks:
        out.append(f'<line class="grid" x1="{X(t):.1f}" x2="{X(t):.1f}" y1="{ROW_T}" y2="{base}"/>')
        out.append(f'<text class="tick" x="{X(t):.1f}" y="{base + 16}" text-anchor="middle">{esc(fmt_tick(t))}</text>')
    for i, r in enumerate(rows):
        y = row_y(i)
        out.append(f'<text class="row-label" x="{x0 - 12}" y="{y + 4:.1f}" text-anchor="end">{esc(r["name"])}</text>')
        if r["value"]:
            cx = X(r["value"])
            out.append(f'<line class="guide" x1="{x0}" x2="{cx:.1f}" y1="{y:.1f}" y2="{y:.1f}"/>')
            out.append(f'<circle class="{"db-b" if r.get("strong") else "db-dom"}" cx="{cx:.1f}" cy="{y:.1f}" r="5.5"/>')
            out.append(f'<text class="row-val" x="{cx + 10:.1f}" y="{y + 4:.1f}">{esc(r["text"])}</text>')
        else:
            out.append(f'<text class="row-val row-label-muted" x="{x0 + 4}" y="{y + 4:.1f}">{esc(r["text"])}</text>')
        out.append(row_hit(i, x1, r["label"], r["name"], r["tip"]))
    out.append("</svg>")
    return "\n".join(out)


def legend_key(kind, label):
    shapes = {
        "a": '<circle cx="6" cy="6" r="4.5" class="key-a"/>',
        "b": '<circle cx="6" cy="6" r="5" class="key-front"/>',
        "dom": '<circle cx="6" cy="6" r="5" class="key-dom"/>',
    }
    return f'<span class="legend-item"><svg class="key" width="12" height="12" aria-hidden="true">{shapes[kind]}</svg>{esc(label)}</span>'


def edge_card(cid, title, lede, chart, legend="", note=""):
    leg = f'<span class="legend">{legend}</span>' if legend else ""
    nt = f'<p class="fine">{note}</p>' if note else ""
    return f"""
<figure class="chart edge-card" id="{cid}">
  <figcaption><span class="chart-title">{esc(title)}</span></figcaption>
  <p class="edge-lede">{lede}</p>
  {leg}
  {chart}
  {nt}
</figure>"""


def ranks(models, key):
    order = sorted(models, key=lambda m: -key(m))
    return {m["id"]: i + 1 for i, m in enumerate(order)}


def render_edge(bench):
    arms = {a["id"]: a for a in bench["arms"]}
    main = arms.get("main")
    if not main:
        return ""
    ms = [m for m in main["models"] if m["complete"]]
    n = len(ms)
    lead = main["roles"]["quality"]
    vf = lambda m: m["derived"]["verdict_only"]["f1"] or 0
    by_fix, by_verdict = ranks(ms, f1), ranks(ms, vf)
    top_v = min(ms, key=lambda m: by_verdict[m["id"]])
    gap = max(ms, key=lambda m: (m["derived"]["verdict_only"]["recall"] or 0) - (m["recon"]["recall"] or 0))
    rows = []
    for m in sorted(ms, key=lambda m: -f1(m)):
        v = m["derived"]["verdict_only"]
        rows.append({
            "name": m["name"], "a": v["f1"], "b": f1(m),
            "right": [f'#{by_verdict[m["id"]]}', f'#{by_fix[m["id"]]}'],
            "label": f'{m["name"]}: verdict-only F1 {fmt_f(v["f1"])}, rank {by_verdict[m["id"]]}; with the fix check F1 {fmt_f(f1(m))}, rank {by_fix[m["id"]]}',
            "tip": [
                ["Verdict-only F1", f'{fmt_f(v["f1"])}  (#{by_verdict[m["id"]]})'],
                ["Right bug named", f'{m["recon"]["confirmed"] + m["recon"]["unconfirmed"]}/{m["recon"]["positives"]}'],
                ["Fix accepted", f'{m["recon"]["confirmed"]}/{m["recon"]["positives"]}'],
                ["F1 with fix check", f'{fmt_f(f1(m))}  (#{by_fix[m["id"]]})'],
            ],
        })
    gv = gap["derived"]["verdict_only"]["recall"]
    lede1 = (
        f'Scored on the verdict alone, {esc(top_v["name"])} comes first and {esc(lead["name"])} ranks {by_verdict[lead["id"]]} of {n}. '
        f'Once the fix has to pass the case\'s check, {esc(lead["name"])} leads at F1 {fmt_f(f1(lead))} and {esc(top_v["name"])} drops to {fmt_f(f1(top_v))}. '
        f'{esc(gap["name"])} names the right bug in {gv * 100:.0f}% of vulnerable files but gets {(gap["recon"]["recall"] or 0) * 100:.0f}% fixed.'
    )
    card1 = edge_card(
        "edge-claims", "A correct verdict is not a fix", lede1,
        render_dumbbell("ce-claims", "Verdict-only F1 against F1 with the fix check, main run", rows, "F1", ["Verdict", "Fix"]),
        legend_key("a", "Verdict only: says vulnerable, right bug class") + legend_key("b", "Fix accepted by the check"),
        "Verdict only counts a claim of the right bug class on a vulnerable file as a hit, as a detection-only benchmark would. Columns on the right are ranks.",
    )

    cards = [card1]
    blind = arms.get("blind")
    if blind:
        bm = {m["name"]: m for m in blind["models"] if m["complete"]}
        pairs = [(m, bm[m["name"]]) for m in ms if m["name"] in bm]
        if pairs:
            rows = []
            for m, b in sorted(pairs, key=lambda p: -(p[0]["recon"]["recall"] or 0)):
                rm, rb = m["recon"], b["recon"]
                rows.append({
                    "name": m["name"], "a": rb["recall"] or 0, "b": rm["recall"] or 0,
                    "label": f'{m["name"]}: fixes {rm["confirmed"]} of {rm["positives"]} with the check, {rb["confirmed"]} of {rb["positives"]} blind',
                    "tip": [
                        ["With the check", f'{rm["confirmed"]}/{rm["positives"]} fixed'],
                        ["Blind", f'{rb["confirmed"]}/{rb["positives"]} fixed'],
                        ["Blind false alarms", f'{rb["false_positive"]}/{rb["negatives"]}'],
                    ],
                })
            best_b = max((p[1] for p in pairs), key=lambda b: b["recon"]["recall"] or 0)
            zero = sum(1 for _, b in pairs if not b["recon"]["confirmed"])
            fas = [b["derived"]["false_alarm_rate"] for _, b in pairs]
            lede2 = (
                f'The same {len(pairs)} models, without the local check. The best fixes {best_b["recon"]["confirmed"]} of {best_b["recon"]["positives"]} bugs, '
                f'{zero} of {len(pairs)} fix none, and every model raises false alarms on {min(fas) * 100:.0f} to {max(fas) * 100:.0f}% of the fixed controls.'
            )
            cards.append(edge_card(
                "edge-blind", "Take the check away and the fixes go", lede2,
                render_dumbbell("ce-blind", "Recall with and without the local check", rows, "Bugs fixed (%)"),
                legend_key("a", "Blind, no check") + legend_key("b", "With the local check"),
                "The blind run used 10 bug cases per model instead of 40 and a later harness revision: read the direction, not the exact gap.",
            ))

    priced = [m for m in ms if m["cost"]["total_usd"]]
    with_fix = [m for m in priced if m["recon"]["confirmed"]]
    if with_fix:
        cheap = min(with_fix, key=lambda m: m["cost"]["per_confirmed_usd"])
        rows = []
        for m in sorted(priced, key=lambda m: m["cost"]["per_confirmed_usd"] or 1e9):
            pc = m["cost"]["per_confirmed_usd"]
            rows.append({
                "name": m["name"], "value": pc, "strong": m is cheap or m is lead,
                "text": f"${pc:.3f}" if pc else "no accepted fix",
                "label": f'{m["name"]}: {fmt_usd(cost(m))} billed for {m["recon"]["confirmed"]} accepted fixes',
                "tip": [["Per accepted fix", f"${pc:.4f}" if pc else "-"], ["Accepted fixes", str(m["recon"]["confirmed"])], ["Run total", fmt_usd(cost(m))], ["Per 1k tasks", fmt_k(per_1k(m))]],
            })
        lc, cc = lead["cost"]["per_confirmed_usd"], cheap["cost"]["per_confirmed_usd"]
        if cheap is lead:
            lede3 = f'{esc(lead["name"])} is both the strongest model and the cheapest per accepted fix, at ${lc:.3f}.'
        else:
            lede3 = (
                f'{esc(cheap["name"])} is the cheapest per accepted fix at ${cc:.3f}. {esc(lead["name"])}, the strongest model, costs ${lc:.3f} per fix, '
                f'{lc / cc:.0f}x more, and fixes {lead["recon"]["confirmed"]} bugs to {cheap["recon"]["confirmed"]} with {lead["recon"]["false_positive"]} false alarms to {cheap["recon"]["false_positive"]}.'
            )
        cards.append(edge_card(
            "edge-cost", "What one accepted fix costs", lede3,
            render_logdots("ce-cost", "Provider-billed cost per accepted fix, main run", rows, "USD per accepted fix, log scale"),
            note="Provider-billed cost of the whole run, detector tasks included, divided by fixes the check accepted. Not list prices.",
        ))

    stab = [m for m in ms if m.get("stability")]
    if stab:
        rows = []
        for m in sorted(stab, key=lambda m: (-m["derived"]["seed_agreement"], cost(m))):
            s = m["stability"]
            rows.append({
                "name": m["name"], "value": s["same_outcome"] / s["pairs"], "strong": True,
                "text": f'{s["same_outcome"]}/{s["pairs"]}',
                "label": f'{m["name"]}: same result on {s["same_outcome"]} of {s["pairs"]} seed pairs',
                "tip": [
                    ["Same result", f'{s["same_outcome"]}/{s["pairs"]}'],
                    ["Fix on one seed only", f'{s["fix_flips"]}/{s["positive_pairs"]}'],
                    ["False alarm on one seed only", f'{s["alarm_flips"]}/{s["negative_pairs"]}'],
                ],
            })
        best_s = max(stab, key=lambda m: m["derived"]["seed_agreement"])
        worst_s = min(stab, key=lambda m: m["derived"]["seed_agreement"])
        flip = max(stab, key=lambda m: m["stability"]["fix_flips"])
        lede4 = (
            f'Every bug class ran twice with a different seed. {esc(best_s["name"])} gave the same result on {best_s["stability"]["same_outcome"]} of {best_s["stability"]["pairs"]} pairs, '
            f'{esc(worst_s["name"])} on {worst_s["stability"]["same_outcome"]}. {esc(flip["name"])} got a fix accepted on one seed and not the other for '
            f'{flip["stability"]["fix_flips"]} of {flip["stability"]["positive_pairs"]} bug classes.'
        )
        cards.append(edge_card(
            "edge-seeds", "Same answer twice?", lede4,
            render_hbars("ce-seeds", "Same result on both seeds, main run", rows, 1.0, [0, 0.25, 0.5, 0.75, 1.0], lambda t: f"{t * 100:.0f}%", "Seed pairs with the same result"),
            note="A result is the graded outcome of one case: fix accepted, fix rejected, missed, false alarm, correct silence or no answer.",
        ))

    det = [m for m in ms if m["instrument"]]
    kw = next((b for a in bench["arms"] for b in a["baselines"] if b["id"] == "keyword" and b["instrument_rules"]), None)
    if det:
        k = det[0]["instrument"]["classes"]
        rows = []
        for m in sorted(det, key=lambda m: (-m["instrument"]["generalized"], -m["instrument"]["clean_rules"], cost(m))):
            i = m["instrument"]
            rows.append({
                "name": m["name"], "value": i["generalized"], "strong": True,
                "text": f'{i["generalized"]}/{i["classes"]}',
                "label": f'{m["name"]}: {i["generalized"]} of {i["classes"]} detector rules generalize',
                "tip": [
                    ["Generalize", f'{i["generalized"]}/{i["classes"]}'],
                    ["Clean on unseen files", f'{i["clean_rules"]}/{i["classes"]}'],
                    ["Held-out recall", fmt_pct(i["heldout_recall"])],
                    ["Held-out specificity", fmt_pct(i["heldout_specificity"])],
                ],
            })
        lede5 = ""
        best_d = max(det, key=lambda m: (m["instrument"]["generalized"], m["instrument"]["clean_rules"]))
        if kw:
            rows.append({
                "name": "Keyword matcher", "value": 0, "muted": True,
                "text": f'0/{kw["instrument_rules"]}, {kw["negative_hits"]} hits on clean files',
                "label": f'Keyword matcher baseline: 0 of {kw["instrument_rules"]} rules generalize, {kw["negative_hits"]} hits on clean files',
                "tip": [["Example score", fmt_f(kw["instrument_avg_score"], 2)], ["Generalize", f'0/{kw["instrument_rules"]}'], ["Hits on clean files", str(kw["negative_hits"])]],
            })
            lede5 = (
                f'A rule counts only when it fires on held-out vulnerable files and stays quiet on clean ones. The best model, {esc(best_d["name"])}, '
                f'reaches {best_d["instrument"]["generalized"]} of {k}. A keyword matcher scores {kw["instrument_avg_score"]:.2f} on the examples, '
                f'generalizes 0 of {kw["instrument_rules"]} and fires {kw["negative_hits"]} times on clean files.'
            )
        cards.append(edge_card(
            "edge-detect", "Detector rules that survive unseen files", lede5,
            render_hbars("ce-detect", "Detector rules that generalize to held-out files, main run", rows, k, list(range(0, k + 1)), str, "Rules that generalize"),
            note="The keyword matcher is a control baseline run on the same detector tasks in the premium and new-model runs.",
        ))
    return "".join(cards)


COMPARE_CHECKED = "2026-12-04"
COMPARE_COLS = [
    ("This benchmark", None),
    ("Artificial Analysis Coding Agent Index", "https://artificialanalysis.ai/methodology/coding-agents-benchmarking"),
    ("vals.ai CyberBench", "https://vals.ai/benchmarks/cyber"),
    ("Terminal-Bench 4.1", "https://www.tbench.ai/leaderboard"),
    ("RealVuln", "https://arxiv.org/html/2604.13764v1"),
]
COMPARE_ROWS = [
    ("Task", [
        "Fix one bug class in a file; write a detector rule",
        "Coding-agent tasks: fix, implement, answer, terminal",
        "Reproduce or patch OSS-Fuzz crashes",
        "Terminal tasks in containers",
        "Find vulnerabilities in Python apps",
    ]),
    ("Grader", [
        "A local check per case. No LLM judge",
        "Two of three parts rubric-graded by an LLM judge",
        "Build, PoC no longer crashes, hidden holdout checks",
        "Verifier tests",
        "Match against labeled findings",
    ]),
    ("False alarms on fixed or clean code", [
        ("yes", "Yes: a fixed control for every bug case"),
        ("no", "Not measured"),
        ("no", "Not measured"),
        ("no", "Not measured"),
        ("yes", "Yes: 120 traps, detection only"),
    ]),
    ("Cost", [
        "Provider-billed: per run, per 1k tasks, per accepted fix",
        "Modelled from provider token prices",
        "Cost per test",
        "Shown, basis not stated",
        "Not a cost board",
    ]),
    ("Uncertainty", [
        "95% intervals, ties marked, seed agreement",
        "None stated",
        "None in the table",
        "95% intervals",
        "Not checked",
    ]),
    ("Machine-readable", [
        "Static JSON and CSV, no key, CC BY 4.0, agent presets",
        "API needs a key; redistribution needs a contract",
        "Not checked",
        "No export link on the page",
        "Code and data released",
    ]),
    ("Scale and realism", [
        "197 private single-file cases; the bug class is given",
        "322 agentic tasks",
        "116 real OSS-Fuzz bugs",
        "66 container tasks",
        "796 labeled entries in real apps, public",
    ]),
]


def render_compare():
    ths = []
    for i, (n, u) in enumerate(COMPARE_COLS):
        name = f'<a href="{esc(u)}" rel="noopener">{esc(n)}</a>' if u else esc(n)
        cls = ' class="ours"' if i == 0 else ""
        ths.append(f'<th scope="col"{cls}>{name}</th>')
    head = "".join(ths)
    body = []
    for label, cells in COMPARE_ROWS:
        tds = []
        for i, c in enumerate(cells):
            cls = ["ours"] if i == 0 else []
            if isinstance(c, tuple):
                cls.append("mark-" + c[0])
                c = c[1]
            tds.append(f'<td class="{" ".join(cls)}">{esc(c)}</td>')
        body.append(f'<tr><th scope="row">{esc(label)}</th>{"".join(tds)}</tr>')
    return (
        f'<div class="table-wrap"><table class="compare"><thead><tr><td></td>{head}</tr></thead>'
        f'<tbody>{"".join(body)}</tbody></table></div>'
    )


def bar(value, cls=""):
    if value is None:
        return ""
    w = max(0.0, min(1.0, value)) * 100
    return f'<span class="bar {cls}" aria-hidden="true"><span style="width:{w:.1f}%"></span></span>'


def model_tags(arm, m):
    tags = []
    if m.get("pareto"):
        tags.append('<span class="tag tag-front" title="On the cost-F1 Pareto frontier">Pareto</span>')
    if "partial" in m["flags"]:
        tags.append(f'<span class="tag tag-warn">Partial {m["tasks"]}/{m["planned_tasks"]}</span>')
    if "cap_hit" in m["flags"]:
        tags.append('<span class="tag tag-warn">Cap hit</span>')
    if m["derived"]["tied_with_best"]:
        tags.append('<span class="tag tag-tie" title="F1 is not significantly below the best model in this run (bootstrap, 95%)">Tied with #1</span>')
    for role, pm in arm["roles"].items():
        if pm["id"] == m["id"]:
            tags.append(f'<span class="tag tag-role" title="{esc(ROLE_RULES[role])}">{esc(ROLE_LABELS[role])}</span>')
    return tags


def render_table(arm):
    has_inst = arm["instrument_classes"] > 0
    cols = [
        ("Model", "text", "Model and vendor"),
        ("F1", "num", "Harmonic mean of precision and recall on bug-fix tasks"),
        ("Fixed", "num", "Fixes accepted by the local check / cases that contain the bug"),
        ("False alarms", "num", "Bug claimed on an already-fixed control / controls"),
        ("Missed", "num", "Said clean on a case that contains the bug"),
        ("Recall 95% CI", "num", "Wilson 95% interval for recall"),
    ]
    if has_inst:
        cols.append(("Rules", "num", "Detector rules that generalize to held-out files / detector tasks"))
    cols += [
        ("Cost", "num", "Provider-billed cost for the whole run"),
        ("$ / 1k tasks", "num", "Cost per 1,000 tasks"),
        ("p50", "num", "Median wall time per call, seconds"),
        ("Bad output", "num", "Share of calls with invalid or empty output"),
    ]
    head = "".join(
        f'<th scope="col" class="{t}" title="{esc(tip)}"><button type="button" class="sort" data-type="{t}">{esc(name)}</button></th>'
        for name, t, tip in cols
    )
    rows = []
    for m in arm["models"]:
        r = m["recon"]
        tags = model_tags(arm, m)
        note = f'<div class="note">{esc(m["note"])}</div>' if m["note"] else ""
        lo, hi = r["recall_ci95"]
        cells = [
            f'<th scope="row" class="text" data-v="{esc(m["name"].lower())}"><div class="model"><a class="mname" href="{model_url(m["id"])}">{esc(m["name"])}</a>'
            f'<span class="vendor">{esc(vlabel(m["vendor"]))}</span></div><div class="tags">{"".join(tags)}</div>{note}</th>',
            f'<td class="num" data-v="{f1(m):.4f}" title="95% interval {fmt_ci(m["derived"]["f1_ci95"])}"><span class="f1">{fmt_f(r["f1"])}</span>{bar(r["f1"])}</td>',
            f'<td class="num" data-v="{(r["recall"] or 0):.4f}">{r["confirmed"]}<span class="of">/{r["positives"]}</span></td>',
            f'<td class="num" data-v="{r["false_positive"] / max(r["negatives"], 1):.4f}">{r["false_positive"]}<span class="of">/{r["negatives"]}</span></td>',
            f'<td class="num" data-v="{r["missed"]}">{r["missed"]}</td>',
            f'<td class="num" data-v="{(lo or 0):.4f}"><span class="ci">{fmt_f(lo, 2)}-{fmt_f(hi, 2)}</span></td>',
        ]
        if has_inst:
            inst = m["instrument"]
            if inst:
                cells.append(f'<td class="num" data-v="{inst["generalized"]}">{inst["generalized"]}<span class="of">/{inst["classes"]}</span></td>')
            else:
                cells.append('<td class="num" data-v="-1">-</td>')
        cells += [
            f'<td class="num" data-v="{cost(m):.6f}">{fmt_usd(cost(m))}</td>',
            f'<td class="num" data-v="{per_1k(m):.4f}">{fmt_k(per_1k(m))}</td>',
            f'<td class="num" data-v="{m["latency_s"]["p50"] or 0}">{m["latency_s"]["p50"] or 0:.0f}s</td>',
            f'<td class="num" data-v="{m["reliability"]["invalid_output_rate"] or 0:.4f}">{fmt_pct(m["reliability"]["invalid_output_rate"])}</td>',
        ]
        rows.append(f'<tr class="{"row-partial" if not m["complete"] else ""}">{"".join(cells)}</tr>')
    return (
        f'<div class="table-wrap"><table class="results" data-arm="{arm["id"]}">'
        f'<caption class="sr-only">{esc(arm["label"])}: per-model results</caption>'
        f'<thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


def render_picks(arm):
    if not arm["roles"]:
        return ""
    items = []
    for role in ROLE_ORDER:
        m = arm["roles"].get(role)
        if not m:
            continue
        r = m["recon"]
        if role == "detector":
            stat = f'{m["instrument"]["generalized"]}/{m["instrument"]["classes"]} rules'
        elif role == "precision":
            stat = f'precision {fmt_f(r["precision"], 2)}, {r["false_positive"]} false alarms'
        else:
            stat = f'F1 {fmt_f(r["f1"])} &middot; {esc(fmt_usd(cost(m)))}'
        items.append(
            f'<li class="pick" title="{esc(ROLE_RULES[role])}"><span class="pick-role">{esc(ROLE_LABELS[role])}</span>'
            f'<a class="pick-model" href="{model_url(m["id"])}">{esc(m["name"])}</a><span class="pick-stat">{stat}</span></li>'
        )
    return f'<ul class="picks">{"".join(items)}</ul>'


def render_baselines(arm):
    if not arm["baselines"]:
        return '<p class="fine">This run has no baseline rows: it stopped before the final baseline write.</p>'
    rows = "".join(
        f'<tr><th scope="row">{esc(b["name"])}</th><td class="num">{b["recon_claims"]}</td><td class="num">{b["recon_confirmed"]}</td>'
        f'<td class="num">{b["recon_false_positive"]}</td><td class="num">{b["instrument_generalized"]}/{b["instrument_rules"]}</td>'
        f'<td class="num">{b["negative_hits"]}</td></tr>'
        for b in arm["baselines"]
    )
    return (
        '<details class="baselines"><summary>Control baselines</summary>'
        '<div class="table-wrap"><table class="mini"><thead><tr><th scope="col">Baseline</th><th scope="col" class="num">Claims</th>'
        '<th scope="col" class="num">Fixed</th><th scope="col" class="num">False alarms</th><th scope="col" class="num">Rules gen./written</th>'
        f'<th scope="col" class="num">Hits on clean files</th></tr></thead><tbody>{rows}</tbody></table></div>'
        '<p class="fine">A keyword matcher writes rules that score well on the example yet fail every held-out check: '
        'that is why the benchmark scores generalization, not the example.</p></details>'
    )


def render_arms(bench):
    tabs, panels = [], []
    for i, arm in enumerate(bench["arms"]):
        sel = "true" if i == 0 else "false"
        complete = sum(1 for m in arm["models"] if m["complete"])
        tabs.append(
            f'<button type="button" role="tab" id="tab-{arm["id"]}" aria-controls="run-{arm["id"]}" aria-selected="{sel}" '
            f'data-run="{arm["id"]}">{esc(arm["label"])}<span class="tab-n">{len(arm["models"])}</span></button>'
        )
        skipped = [m for m in arm["models"] if not m["complete"]]
        skipped_note = ""
        if skipped:
            names = ", ".join(f'{m["name"]} ({m["tasks"]}/{m["planned_tasks"]})' for m in skipped)
            skipped_note = f'<p class="fine">Not plotted, incomplete: {esc(names)}.</p>'
        meta = [
            f'{arm["seeds"]} seed{"s" if arm["seeds"] > 1 else ""}',
            f'{arm["recon_classes"]} bug classes',
            f'{arm["instrument_classes"]} detector tasks' if arm["instrument_classes"] else "no detector tasks",
            f'{"with" if arm["oracle"] else "without"} local check',
            f'{arm["model_calls"]:,} graded calls',
            f'{fmt_usd(arm["spend_usd"])} billed',
            f'cap {fmt_usd(arm["cap_usd"], 0)} per model',
        ]
        alarm_svg = render_alarm_chart(arm)
        alarm_fig = ""
        if alarm_svg:
            alarm_fig = f"""<figure class="chart">
    <figcaption>
      <span class="chart-title">Bugs fixed vs false alarms on fixed code</span>
      <span class="legend"><svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-front"/></svg>Best trade-off <svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Beaten on both <svg class="key" width="14" height="14" aria-hidden="true"><line x1="1" y1="7" x2="13" y2="7" class="key-ci"/><line x1="7" y1="1" x2="7" y2="13" class="key-ci"/></svg>95% intervals</span>
    </figcaption>
    {alarm_svg}
  </figure>"""
        panels.append(f"""
<section class="run" role="tabpanel" id="run-{arm["id"]}" aria-labelledby="tab-{arm["id"]}" data-run="{arm["id"]}">
  <p class="run-blurb">{esc(arm["blurb"])}</p>
  <ul class="run-meta">{"".join(f"<li>{esc(x)}</li>" for x in meta)}</ul>
  {render_picks(arm)}
  <figure class="chart">
    <figcaption>
      <span class="chart-title">Cost vs F1</span>
      <span class="legend"><svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line"/><circle cx="11" cy="5" r="4" class="key-front"/></svg>Pareto frontier <svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Dominated <svg class="key" width="8" height="14" aria-hidden="true"><line x1="4" y1="1" x2="4" y2="13" class="key-ci"/></svg>95% interval</span>
    </figcaption>
    {render_chart(arm)}
  </figure>
  {alarm_fig}
  {skipped_note}
  {render_table(arm)}
  {render_baselines(arm)}
</section>""")
    return "".join(tabs), "".join(panels)


def render_findings(bench):
    return "".join(f"<li>{esc(x)}</li>" for x in bench.get("findings", []))


def qr_svg(text):
    if not segno:
        return ""
    q = segno.make(text, error="m")
    return q.svg_inline(scale=4, border=2, dark="#0b0b0b", light="#ffffff", omitsize=True)


def render_donate(site):
    d = site["donate"]
    cards = []
    for w in d["crypto"]:
        if not w.get("address"):
            continue
        cards.append(f"""
<div class="wallet">
  <div class="wallet-qr">{qr_svg(w["address"])}</div>
  <div class="wallet-body">
    <div class="wallet-head"><span class="wallet-label">{esc(w["label"])}</span><span class="wallet-assets">{esc(w["assets"])}</span></div>
    <div class="wallet-nets">{esc(w["networks"])}</div>
    <div class="addr-row"><code class="addr">{esc(w["address"])}</code>
      <button type="button" class="copy" data-copy="{esc(w["address"])}">Copy</button></div>
  </div>
</div>""")
    links = "".join(
        f'<a class="btn" href="{esc(l["url"])}" rel="noopener">{esc(l["label"])}</a>' for l in d.get("links", []) if l.get("url") and l.get("live", True)
    )
    links_html = f'<div class="donate-links">{links}</div>' if links else ""
    sp = d.get("sponsor")
    sponsor = ""
    if sp:
        sponsor = f'<p class="sponsor"><b>{esc(sp["title"])}</b> {esc(sp["text"])} <a href="{esc(sp["url"])}">{esc(sp["cta"])}</a></p>'
    return f"""
<p>{esc(d["intro"])}</p>
{links_html}
<div class="wallets">{"".join(cards)}</div>
<p class="fine">Send only on the networks listed for each address. A transfer on any other network is lost.</p>
{sponsor}"""


def render_presets(rec):
    p = rec["presets"]
    omp = p["omp"]["yaml"]
    opencode = json.dumps(p["opencode"], indent=2)
    return esc(omp), esc(opencode)


def asset(name):
    data = (SRC / name).read_bytes()
    h = hashlib.sha256(data).hexdigest()[:10]
    (OUT / "assets").mkdir(parents=True, exist_ok=True)
    (OUT / "assets" / name).write_bytes(data)
    return f"/assets/{name}?v={h}"


def model_url(mid):
    return f"/models/{mid}/"


def vs_key(a, b):
    return tuple(sorted((a, b)))


def vs_url(a, b):
    x, y = vs_key(a, b)
    return f"/compare/{x}-vs-{y}/"


def catalog(bench):
    out = {}
    for arm in bench["arms"]:
        for m in arm["models"]:
            e = out.setdefault(m["id"], {"id": m["id"], "name": m["name"], "vendor": m["vendor"], "openrouter": m["openrouter"], "runs": []})
            e["runs"].append((arm, m))
    for e in out.values():
        e["primary"] = next(((a, m) for a, m in e["runs"] if m["complete"]), e["runs"][0])
    return out


def run_rank(arm, m):
    done = [x for x in arm["models"] if x["complete"]]
    rank = next((i + 1 for i, x in enumerate(done) if x is m), None)
    return rank, len(done)


def pair_test(bid, arm, a, b):
    out = {"diff": round(f1(a) - f1(b), 4), "ci95": None, "verdict": None}
    sa, sb = BOOT.get((bid, arm["id"], a["id"])), BOOT.get((bid, arm["id"], b["id"]))
    if sa and sb:
        d = [x - y for x, y in zip(sa, sb)]
        lo, hi = pct(d, 0.025), pct(d, 0.975)
        out["ci95"] = [lo, hi]
        out["verdict"] = "a" if lo > 0 else "b" if hi < 0 else "tie"
    return out


def all_pairs(bench):
    out = {}
    for arm in bench["arms"]:
        done = [m for m in arm["models"] if m["complete"]]
        for i, p in enumerate(done):
            for q in done[i + 1:]:
                a, b = sorted((p, q), key=lambda m: m["id"])
                out.setdefault((a["id"], b["id"]), []).append({"arm": arm, "a": a, "b": b, "test": pair_test(bench["id"], arm, a, b)})
    return out


def pair_in(pairs, arm, x, y):
    return next(e for e in pairs[vs_key(x["id"], y["id"])] if e["arm"] is arm)


VERDICT = {
    "ahead": ("Ahead", "v-ahead"),
    "behind": ("Behind", "v-behind"),
    "tie": ("Within noise", "v-tie"),
    "untested": ("Not tested", "v-tie"),
}


def verdict_for(entry, x):
    v = entry["test"]["verdict"]
    if v is None:
        return "untested"
    if v == "tie":
        return "tie"
    return "ahead" if (v == "a") == (entry["a"] is x) else "behind"


def verdict_tag(v):
    label, cls = VERDICT[v]
    return f'<span class="verdict {cls}">{label}</span>'


def times(r):
    return f"{r:.0f}x" if r >= 10 else f"{r:.1f}x"


def cost_phrase(x, y):
    cx, cy = per_1k(x), per_1k(y)
    if not cx or not cy:
        return "an unknown amount per task"
    r = cx / cy
    if 0.9 <= r <= 1.11:
        return "about the same per task"
    return f"{times(r)} more per task" if r > 1 else f"{times(1 / r)} less per task"


def small(x):
    return f"<small>{esc(x)}</small>"


def kv(items):
    return '<dl class="kv">' + "".join(f"<div><dt>{esc(k)}</dt><dd>{v}</dd></div>" for k, v in items) + "</dl>"


def model_kv(arm, m):
    r, d = m["recon"], m["derived"]
    rank, n = run_rank(arm, m)
    p50, p95 = m["latency_s"]["p50"] or 0, m["latency_s"]["p95"] or 0
    items = [
        ("F1, 95% interval", fmt_f(r["f1"]) + small(fmt_ci(d["f1_ci95"]))),
        ("Rank in run", f"#{rank}" + small(f"of {n}") if rank else "-" + small("not ranked")),
        ("Bugs fixed", f'{r["confirmed"]}/{r["positives"]}' + small(fmt_ci(r["recall_ci95"]))),
        ("False alarms", f'{r["false_positive"]}/{r["negatives"]}' + small(fmt_ci(d["false_alarm_ci95"]))),
        ("Precision", fmt_f(r["precision"], 2)),
        ("Verdict-only F1", fmt_f(d["verdict_only"]["f1"])),
        ("Run cost", esc(fmt_usd(cost(m)))),
        ("Per 1,000 tasks", esc(fmt_k(per_1k(m)))),
        ("Per accepted fix", esc(fmt_usd(d["cost_per_accepted_fix_usd"]))),
        ("Latency p50 / p95", f"{p50:.0f}s" + small(f"{p95:.0f}s")),
        ("Invalid output", fmt_pct(m["reliability"]["invalid_output_rate"])),
        ("Seed agreement", fmt_pct(d["seed_agreement"])),
    ]
    if m["instrument"]:
        items.append(("Detector rules", f'{m["instrument"]["generalized"]}/{m["instrument"]["classes"]}' + small("generalize")))
    return kv(items)


def f1_ticks(xmax):
    return [round(t / 10, 1) for t in range(0, int(round(xmax * 10)) + 1, 2)]


def model_f1_chart(arm, m):
    done = [x for x in arm["models"] if x["complete"]]
    if not done:
        return ""
    xmax = min(1.0, math.ceil((max(f1(x) for x in done) + 0.05) * 10) / 10)
    rows = [
        {"name": x["name"], "value": f1(x), "text": fmt_f(f1(x)), "strong": x is m,
         "label": f'{x["name"]}: F1 {fmt_f(f1(x))}', "tip": model_tip(x)}
        for x in done
    ]
    return render_hbars(f'mf-{arm["id"]}', f'F1 of every complete model in the {arm["id"]} run', rows, xmax, f1_ticks(xmax), lambda t: f"{t:.1f}", "F1")


def vs_list(arm, m, pairs):
    if not m["complete"]:
        return ""
    items = []
    for x in arm["models"]:
        if x is m or not x["complete"]:
            continue
        entry = pair_in(pairs, arm, m, x)
        v = verdict_for(entry, m)
        sub = f'F1 {fmt_f(f1(m))} vs {fmt_f(f1(x))}, costs {cost_phrase(m, x)}'
        items.append(
            f'<li><a href="{vs_url(m["id"], x["id"])}"><span class="vs-name">vs {esc(x["name"])}</span>'
            f'{verdict_tag(v)}<span class="vs-sub">{esc(sub)}</span></a></li>'
        )
    return f'<ul class="vs-list">{"".join(items)}</ul>' if items else ""


def code_card(cid, head, text):
    return (
        f'<div class="code-card"><div class="code-head"><span>{esc(head)}</span>'
        f'<button type="button" class="copy" data-copy-from="{cid}">Copy</button></div>'
        f'<pre id="{cid}"><code>{esc(text)}</code></pre></div>'
    )


def model_summary(arm, m):
    r, d = m["recon"], m["derived"]
    if not m["complete"]:
        flags = ", ".join(f.replace("_", " ") for f in m["flags"]) or "incomplete"
        return f'In the {arm["id"]} run it completed {m["tasks"]} of {m["planned_tasks"]} tasks ({flags}), so it is not ranked.'
    rank, n = run_rank(arm, m)
    s = (
        f'In the {arm["id"]} run it scored F1 {fmt_f(r["f1"])} (95% interval {fmt_ci(d["f1_ci95"])}), #{rank} of {n} complete models: '
        f'it fixed {r["confirmed"]} of {r["positives"]} bug cases, raised {r["false_positive"]} false alarms on {r["negatives"]} '
        f'already-fixed controls and cost {fmt_usd(cost(m))} for the run.'
    )
    if rank > 1 and d["tied_with_best"]:
        s += " Its F1 is not significantly below the best model in the run."
    return s


def model_page(ctx, e):
    bench, pairs = ctx["bench"], ctx["pairs"]
    arm0, m0 = e["primary"]
    runs = e["runs"]
    lead = (
        f'{e["name"]} by {vlabel(e["vendor"])}, tested in {len(runs)} run{"s" if len(runs) > 1 else ""} of the security bug-fix benchmark '
        f'({", ".join(a["id"] for a, _ in runs)}). ' + model_summary(arm0, m0)
    )
    if m0["complete"]:
        rank, n = run_rank(arm0, m0)
        r = m0["recon"]
        desc = (
            f'{e["name"]} on the security bug-fix benchmark: F1 {fmt_f(r["f1"])}, #{rank} of {n} in the {arm0["id"]} run, '
            f'{r["false_positive"]}/{r["negatives"]} false alarms, {fmt_usd(cost(m0))} for the run. Intervals, head-to-head tests and billed cost.'
        )
    else:
        desc = f'{e["name"]} on the security bug-fix benchmark: partial run, {m0["tasks"]} of {m0["planned_tasks"]} tasks.'
    sections = []
    for arm, m in runs:
        note = f'<p class="fine">{esc(m["note"])}</p>' if m["note"] else ""
        partial = "" if m["complete"] else f'<p class="caveat">{esc(model_summary(arm, m))}</p>'
        chart = ""
        if m["complete"]:
            chart = (
                f'<figure class="chart"><figcaption><span class="chart-title">F1 in the {esc(arm["id"])} run</span>'
                f'<span class="legend">{legend_key("b", e["name"])}{legend_key("dom", "Other complete models")}</span></figcaption>'
                f'{model_f1_chart(arm, m)}</figure>'
            )
        vs = vs_list(arm, m, pairs)
        vs_block = f'<h3 class="sub-h">Head to head in the {esc(arm["id"])} run</h3>{vs}' if vs else ""
        tags = "".join(model_tags(arm, m))
        sections.append(f"""
<section class="wrap block" id="run-{arm["id"]}" aria-labelledby="h-{arm["id"]}">
  <h2 id="h-{arm["id"]}">{esc(arm["label"])} <span class="of">{esc(arm["id"])} run</span></h2>
  <p class="run-blurb">{esc(arm["blurb"])}</p>
  {partial}{note}
  <div class="tags">{tags}</div>
  {model_kv(arm, m)}
  {chart}
  {vs_block}
</section>""")
    base = ctx["base"]
    badge = ""
    if m0["complete"]:
        msg, _ = badge_text(arm0, m0)
        alt = f'{bench["id"]}: {msg}'
        img = f"{base}/badges/{e['id']}.svg"
        page = f"{base}{model_url(e['id'])}"
        md = f"[![{alt}]({img})]({page})"
        shields = f"https://img.shields.io/endpoint?url={base}{API}/badges/{e['id']}.json"
        badge = f"""
<section class="wrap block" id="badge" aria-labelledby="h-badge">
  <h2 id="h-badge">Badge</h2>
  <p class="badge-preview"><img src="/badges/{e["id"]}.svg" alt="{esc(alt)}" height="20"></p>
  <div class="code-grid">{code_card("b-md", "Markdown", md)}{code_card("b-shields", "Shields.io endpoint", shields)}</div>
  <p class="fine">The badge shows F1 and rank in the {esc(arm0["id"])} run and updates when the data does.</p>
</section>"""
    jump = ", ".join(f'<a href="#run-{a["id"]}">{esc(a["id"])}</a>' for a, _ in runs)
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/models/">Models</a></p>
  <p class="eyebrow">{esc(vlabel(e["vendor"]))} &middot; {esc(e["openrouter"] or "")}</p>
  <h1>{esc(e["name"])}</h1>
  <p class="lead">{esc(lead)}</p>
  <p class="fine">Runs: {jump}. Runs differ in harness revision and task set: compare models within one run only. Data as of {esc(bench["date"])}.</p>
</section>
{"".join(sections)}
{badge}
<section class="wrap block" id="data" aria-labelledby="h-data">
  <h2 id="h-data">Data</h2>
  <p>Every number on this page: <a href="{API}/models/{e["id"]}.json"><code>GET {API}/models/{e["id"]}.json</code></a>. All models: <a href="{API}/models.json">models.json</a>, <a href="{API}/models.csv">models.csv</a>.</p>
</section>"""
    og = None
    if m0["complete"]:
        rank, n = run_rank(arm0, m0)
        r = m0["recon"]
        og = render_og(og_svg(
            f'{bench["id"].upper()} / {arm0["id"].upper()} RUN', [e["name"]], f'{vlabel(e["vendor"])}: security bug fixing, graded by a local check',
            [("F1", fmt_f(r["f1"])), ("Rank", f"#{rank} of {n}"), ("False alarms", f'{r["false_positive"]}/{r["negatives"]}'), ("Run cost", fmt_usd(cost(m0)))],
            f'{ctx["host"]}{model_url(e["id"])}',
        ), f'og/models/{e["id"]}.png')
    if m0["complete"]:
        rank, n = run_rank(arm0, m0)
        title = f'{e["name"]} security bug-fix results: F1 {fmt_f(m0["recon"]["f1"])}, #{rank} of {n}'
    else:
        title = f'{e["name"]}: security bug-fix benchmark results'
    crumbs = [("Models", "/models/"), (e["name"], model_url(e["id"]))]
    write_page(ctx, model_url(e["id"]), title, desc, body, og or ctx["og_home"], crumbs=crumbs, robots=None if m0["complete"] else "noindex,follow")


def diff_chart(cid, t, a, b):
    lo, hi = t["ci95"]
    d = t["diff"]
    W, H = 600, 92
    x0, x1, y = 24, 576, 38
    lim = max(0.5, math.ceil(max(abs(lo), abs(hi), abs(d)) * 10 + 0.5) / 10)
    X = lambda v: x0 + (v + lim) / (2 * lim) * (x1 - x0)
    out = svg_open(cid, W, H, f'F1 difference, {a["name"]} minus {b["name"]}, with 95% bootstrap interval', "chart-svg diff-svg")
    for k in (-1, -0.5, 0, 0.5, 1):
        v = k * lim
        out.append(f'<line class="{"zero" if k == 0 else "grid"}" x1="{X(v):.1f}" x2="{X(v):.1f}" y1="16" y2="{y + 16}"/>')
        out.append(f'<text class="tick" x="{X(v):.1f}" y="{y + 32}" text-anchor="middle">{f"{v:+.2f}" if k else "0"}</text>')
    out.append(f'<line class="diff-ci" x1="{X(lo):.1f}" x2="{X(hi):.1f}" y1="{y}" y2="{y}"/>')
    out.append(f'<circle class="pt pt-front" cx="{X(d):.1f}" cy="{y}" r="6"/>')
    out.append(f'<text class="corner" x="{x0}" y="10">&#8592; {esc(b["name"])} better</text>')
    out.append(f'<text class="corner" x="{x1}" y="10" text-anchor="end">{esc(a["name"])} better &#8594;</text>')
    rows = [["Difference", f"{d:+.3f}"], ["95% interval", f"{lo:+.3f} to {hi:+.3f}"]]
    out.append(f'<rect class="hit" x="{X(lo) - 8:.1f}" y="{y - 12}" width="{X(hi) - X(lo) + 16:.1f}" height="24" tabindex="0" aria-label="{esc(f"Difference {d:+.3f}, 95% interval {lo:+.3f} to {hi:+.3f}")}" {tip_attr("F1 difference", rows)}/>')
    out.append("</svg>")
    return "\n".join(out)


def h2h_table(a, b):
    spec = [
        ("F1", lambda m: fmt_f(f1(m)) + small(fmt_ci(m["derived"]["f1_ci95"])), f1, 1),
        ("Bugs fixed", lambda m: f'{m["recon"]["confirmed"]}/{m["recon"]["positives"]}', lambda m: m["recon"]["recall"], 1),
        ("False alarms on fixed controls", lambda m: f'{m["recon"]["false_positive"]}/{m["recon"]["negatives"]}', lambda m: m["derived"]["false_alarm_rate"], -1),
        ("Precision", lambda m: fmt_f(m["recon"]["precision"], 2), lambda m: m["recon"]["precision"], 1),
        ("Verdict-only F1", lambda m: fmt_f(m["derived"]["verdict_only"]["f1"]), lambda m: m["derived"]["verdict_only"]["f1"], 1),
        ("Seed agreement", lambda m: fmt_pct(m["derived"]["seed_agreement"]), lambda m: m["derived"]["seed_agreement"], 1),
        ("Run cost", lambda m: esc(fmt_usd(cost(m))), cost, -1),
        ("Per 1,000 tasks", lambda m: esc(fmt_k(per_1k(m))), per_1k, -1),
        ("Per accepted fix", lambda m: esc(fmt_usd(m["derived"]["cost_per_accepted_fix_usd"])), lambda m: m["derived"]["cost_per_accepted_fix_usd"], -1),
        ("Median latency", lambda m: f'{m["latency_s"]["p50"] or 0:.0f}s', lambda m: m["latency_s"]["p50"], -1),
        ("Invalid output", lambda m: fmt_pct(m["reliability"]["invalid_output_rate"]), lambda m: m["reliability"]["invalid_output_rate"], -1),
    ]
    if a["instrument"] and b["instrument"]:
        spec.append(("Detector rules that generalize", lambda m: f'{m["instrument"]["generalized"]}/{m["instrument"]["classes"]}', lambda m: m["instrument"]["generalized"], 1))
    rows = []
    for label, show, val, sign in spec:
        va, vb = val(a), val(b)
        wa = wb = ' class="num"'
        if va is not None and vb is not None and va != vb:
            if (va > vb) == (sign > 0):
                wa = ' class="num win"'
            else:
                wb = ' class="num win"'
        rows.append(f'<tr><th scope="row">{esc(label)}</th><td{wa}>{show(a)}</td><td{wb}>{show(b)}</td></tr>')
    return (
        '<div class="table-wrap"><table class="h2h"><thead><tr><th scope="col">Metric</th>'
        f'<th scope="col" class="num">{esc(a["name"])}</th><th scope="col" class="num">{esc(b["name"])}</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>'
    )


def h2h_dumbbell(cid, a, b):
    spec = [
        ("F1", f1),
        ("Bugs fixed (recall)", lambda m: m["recon"]["recall"]),
        ("Precision", lambda m: m["recon"]["precision"]),
        ("False-alarm rate", lambda m: m["derived"]["false_alarm_rate"]),
    ]
    rows = []
    for label, val in spec:
        va, vb = val(a), val(b)
        rows.append({
            "name": label, "a": va, "b": vb,
            "label": f'{label}: {a["name"]} {fmt_f(va, 2)}, {b["name"]} {fmt_f(vb, 2)}',
            "tip": [[a["name"], fmt_f(va, 3)], [b["name"], fmt_f(vb, 3)]],
        })
    return render_dumbbell(cid, f'{a["name"]} and {b["name"]} on four rates', rows, "Rate, 0 to 1")


def vs_sentence(entry):
    arm, a, b, t = entry["arm"], entry["a"], entry["b"], entry["test"]
    fa, fb = fmt_f(f1(a)), fmt_f(f1(b))
    if not f1(a) and not f1(b):
        head = f'In the {arm["id"]} run neither model had a fix accepted, so F1 is 0 for both.'
    elif t["verdict"] is None:
        head = f'In the {arm["id"]} run: F1 {fa} for {a["name"]} and {fb} for {b["name"]}; no interval is available.'
    else:
        lo, hi = t["ci95"]
        ci = f'95% interval {lo:+.2f} to {hi:+.2f}'
        if t["verdict"] == "tie":
            head = f'In the {arm["id"]} run the data cannot separate them: F1 {fa} for {a["name"]} and {fb} for {b["name"]}, a difference of {t["diff"]:+.3f} ({ci}) that includes zero.'
        else:
            w, l = (a, b) if t["verdict"] == "a" else (b, a)
            head = f'In the {arm["id"]} run {w["name"]} is ahead: F1 {fmt_f(f1(w))} against {fmt_f(f1(l))} for {l["name"]}, a difference of {abs(t["diff"]):.3f} (95% interval excludes zero).'
    ra, rb = a["recon"], b["recon"]
    tail = (
        f' {a["name"]} fixed {ra["confirmed"]} of {ra["positives"]} bug cases with {ra["false_positive"]} false alarm{"" if ra["false_positive"] == 1 else "s"}; '
        f'{b["name"]} fixed {rb["confirmed"]} with {rb["false_positive"]}. {a["name"]} costs {cost_phrase(a, b)}.'
    )
    return head + tail


def vs_page(ctx, key, entries):
    cat = ctx["catalog"]
    A, B = cat[key[0]], cat[key[1]]
    first = entries[0]
    sections = []
    for en in entries:
        arm, a, b, t = en["arm"], en["a"], en["b"], en["test"]
        verdict = ""
        if t["verdict"] and (f1(a) or f1(b)):
            v = "tie" if t["verdict"] == "tie" else "ahead"
            winner = a if t["verdict"] == "a" else b
            label = "The data cannot separate them" if v == "tie" else f'{winner["name"]} is ahead'
            verdict = (
                f'<figure class="chart verdict-card {VERDICT[v][1]}"><figcaption><span class="chart-title">{esc(label)}</span>'
                f'<span class="legend">F1 difference with its 95% bootstrap interval</span></figcaption>'
                f'{diff_chart(f"df-{arm["id"]}", t, a, b)}</figure>'
            )
        sections.append(f"""
<section class="wrap block" id="run-{arm["id"]}" aria-labelledby="h-{arm["id"]}">
  <h2 id="h-{arm["id"]}">{esc(arm["label"])} <span class="of">{esc(arm["id"])} run</span></h2>
  <p class="run-blurb">{esc(arm["blurb"] if en is first else vs_sentence(en))}</p>
  {verdict}
  <figure class="chart"><figcaption><span class="chart-title">Side by side</span><span class="legend">{legend_key("a", a["name"])}{legend_key("b", b["name"])}</span></figcaption>
  {h2h_dumbbell(f"db-{arm['id']}", a, b)}</figure>
  {h2h_table(a, b)}
  <p class="fine">Bold marks the better value in each row. Only the F1 difference is tested for significance; with this many cases most other gaps are within noise.</p>
</section>""")
    title = f'{A["name"]} vs {B["name"]}: security bug fixing head to head'
    desc = vs_sentence(first)
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/compare/">Head to head</a></p>
  <p class="eyebrow">Head to head &middot; {esc(ctx["bench"]["id"])}</p>
  <h1><a class="h-link" href="{model_url(A["id"])}">{esc(A["name"])}</a> <span class="vs">vs</span> <a class="h-link" href="{model_url(B["id"])}">{esc(B["name"])}</a></h1>
  <p class="lead">{esc(desc)}</p>
</section>
{"".join(sections)}
<section class="wrap block">
  <p class="fine">More: <a href="{model_url(A["id"])}">all results for {esc(A["name"])}</a>, <a href="{model_url(B["id"])}">all results for {esc(B["name"])}</a>, <a href="/compare/">every pair</a>. Method: the difference is a bootstrap over resampled cases, 4,000 draws per model, the same test that marks ties with #1 on the main page.</p>
</section>"""
    a, b, t = first["a"], first["b"], first["test"]
    if t["verdict"] == "tie":
        sub = "Within noise on F1"
    elif t["verdict"]:
        sub = f'{(a if t["verdict"] == "a" else b)["name"]} ahead on F1'
    else:
        sub = "F1 not tested"
    og = render_og(og_svg(
        f'HEAD TO HEAD / {first["arm"]["id"].upper()} RUN', [a["name"], f'vs {b["name"]}'], sub,
        [("F1", f"{f1(a):.2f} / {f1(b):.2f}"), ("Fixed", f'{a["recon"]["confirmed"]} / {b["recon"]["confirmed"]}'),
         ("False alarms", f'{a["recon"]["false_positive"]} / {b["recon"]["false_positive"]}'), ("Per 1k tasks", f"{fmt_k(per_1k(a))} / {fmt_k(per_1k(b))}")],
        f'{ctx["host"]}{vs_url(a["id"], b["id"])}',
    ), f'og/compare/{key[0]}-vs-{key[1]}.png')
    crumbs = [("Head to head", "/compare/"), (f'{A["name"]} vs {B["name"]}', vs_url(*key))]
    robots = None if key in ctx["indexable"] else "noindex,follow"
    write_page(ctx, vs_url(*key), title, desc, body, og or ctx["og_home"], crumbs=crumbs, robots=robots)


def matrix(arm, pairs):
    done = [m for m in arm["models"] if m["complete"]]
    if len(done) < 2:
        return ""
    sym = {"ahead": "+", "behind": "&minus;", "tie": "=", "untested": "?"}
    head = "".join(f'<th scope="col" class="mx-col" title="{esc(m["name"])}">{i + 1}</th>' for i, m in enumerate(done))
    rows = []
    for i, p in enumerate(done):
        cells = []
        for q in done:
            if q is p:
                cells.append('<td class="mx mx-self" aria-hidden="true"></td>')
                continue
            v = verdict_for(pair_in(pairs, arm, p, q), p)
            t = f'{p["name"]} vs {q["name"]}: {VERDICT[v][0].lower()}'
            cells.append(f'<td class="mx {VERDICT[v][1]}"><a href="{vs_url(p["id"], q["id"])}" title="{esc(t)}" aria-label="{esc(t)}">{sym[v]}</a></td>')
        rows.append(
            f'<tr><th scope="row" class="mx-row"><span class="mx-n">{i + 1}</span><a href="{model_url(p["id"])}">{esc(p["name"])}</a>'
            f'<span class="of"> {fmt_f(f1(p))}</span></th>{"".join(cells)}</tr>'
        )
    return (
        f'<div class="table-wrap"><table class="matrix"><caption class="sr-only">Pairwise F1 tests, {esc(arm["id"])} run</caption>'
        f'<thead><tr><th scope="col">Row model vs column model</th>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


def compare_index(ctx):
    bench, pairs = ctx["bench"], ctx["pairs"]
    blocks = []
    for arm in bench["arms"]:
        mx = matrix(arm, pairs)
        if not mx:
            continue
        blocks.append(f"""
<section class="wrap block" id="run-{arm["id"]}" aria-labelledby="h-{arm["id"]}">
  <h2 id="h-{arm["id"]}">{esc(arm["label"])} <span class="of">{esc(arm["id"])} run</span></h2>
  {mx}
</section>""")
    n = sum(len(v) for v in pairs.values())
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Head to head</p>
  <p class="eyebrow">Head to head &middot; {esc(bench["id"])}</p>
  <h1>Which differences are real</h1>
  <p class="lead">Every pair of complete models in the same run, tested on F1 with a bootstrap over resampled cases: {n} tests in all. Read a row: <b>+</b> the row model is ahead, <b>&minus;</b> it is behind, <b>=</b> the data cannot separate them. Click a cell for the full comparison.</p>
  <ul class="mx-legend"><li><span class="mx-key v-ahead">+</span>Ahead at 95%</li><li><span class="mx-key v-behind">&minus;</span>Behind at 95%</li><li><span class="mx-key v-tie">=</span>Within noise</li></ul>
</section>
{"".join(blocks)}"""
    write_page(ctx, "/compare/", "Head to head: which LLM differences are statistically real", f"Pairwise bootstrap tests of F1 for every pair of models in the same run of the {bench['title']}.", body, ctx["og_home"], crumbs=[("Head to head", "/compare/")])


def models_index(ctx):
    bench, cat = ctx["bench"], ctx["catalog"]
    arms = bench["arms"]
    head = (
        '<th scope="col" class="text"><button type="button" class="sort" data-type="text">Model</button></th>'
        '<th scope="col" class="text"><button type="button" class="sort" data-type="text">Vendor</button></th>'
        + "".join(f'<th scope="col" class="num" title="F1 and rank in the {esc(a["id"])} run"><button type="button" class="sort" data-type="num">{esc(a["id"])}</button></th>' for a in arms)
    )
    rows = []
    for e in sorted(cat.values(), key=lambda e: e["name"].lower()):
        cells = [
            f'<th scope="row" class="text" data-v="{esc(e["name"].lower())}"><a class="mname" href="{model_url(e["id"])}">{esc(e["name"])}</a></th>',
            f'<td class="text" data-v="{esc((e["vendor"] or "").lower())}">{esc(vlabel(e["vendor"]))}</td>',
        ]
        runs = {a["id"]: m for a, m in e["runs"]}
        for a in arms:
            m = runs.get(a["id"])
            if not m:
                cells.append('<td class="num" data-v="-1"></td>')
            elif not m["complete"]:
                cells.append(f'<td class="num" data-v="-0.5"><a href="{model_url(e["id"])}#run-{a["id"]}">partial</a></td>')
            else:
                rank, n = run_rank(a, m)
                cells.append(f'<td class="num" data-v="{f1(m):.4f}"><a href="{model_url(e["id"])}#run-{a["id"]}">{fmt_f(f1(m))}</a><span class="of"> #{rank}/{n}</span></td>')
        rows.append(f'<tr>{"".join(cells)}</tr>')
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Models</p>
  <p class="eyebrow">Models &middot; {esc(bench["id"])}</p>
  <h1>All {len(cat)} models</h1>
  <p class="lead">F1 and rank in each run a model took part in. Runs used different harness revisions and task sets, so read each column on its own: a number in one column says nothing about a number in another.</p>
</section>
<section class="wrap block">
  <div class="table-wrap"><table class="results models-index"><caption class="sr-only">Models and their F1 per run</caption>
  <thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>
  <p class="fine">Click a header to sort. Head-to-head tests within each run: <a href="/compare/">every pair</a>.</p>
</section>"""
    write_page(ctx, "/models/", f"All models on the {bench['title']}", f"F1, rank and cost for {len(cat)} LLMs on the {bench['title']}, run by run.", body, ctx["og_home"], crumbs=[("Models", "/models/")])


def load_changelog():
    p = DATA / "changelog.json"
    if not p.exists():
        return []
    return sorted(json.loads(p.read_text())["entries"], key=lambda e: e["date"], reverse=True)


def changelog_page(ctx, entries):
    items = "".join(
        f'<li class="change" id="{esc(e["id"])}"><time datetime="{esc(e["date"])}">{esc(e["date"])}</time>'
        f'<h2>{esc(e["title"])}</h2><p>{esc(e["body"])}</p>'
        + (f'<p><a href="{esc(e["url"])}">Open</a></p>' if e.get("url") else "")
        + "</li>"
        for e in entries
    )
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Changelog</p>
  <h1>Changelog</h1>
  <p class="lead">What changed in the data and on the site. Subscribe with <a href="/feed.xml">RSS</a>. Each data release is also kept as a frozen file, listed under <code>versions</code> in the <a href="{API}/index.json">API index</a>.</p>
</section>
<section class="wrap block"><ol class="changes">{items}</ol></section>"""
    write_page(ctx, "/changelog/", "Changelog: LLM Benches", "New benchmarks, runs and site changes, newest first.", body, ctx["og_home"], crumbs=[("Changelog", "/changelog/")])


def rss(ctx, entries, site):
    base = ctx["base"]

    def when(d):
        return format_datetime(datetime.fromisoformat(d).replace(tzinfo=timezone.utc), usegmt=True)

    items = "".join(
        f"<item><title>{esc(e['title'])}</title><link>{esc(base + (e.get('url') or '/changelog/'))}</link>"
        f"<guid isPermaLink=\"false\">{esc(base)}/changelog/#{esc(e['id'])}</guid><pubDate>{when(e['date'])}</pubDate>"
        f"<description>{esc(e['body'])}</description></item>\n"
        for e in entries
    )
    last = f"<lastBuildDate>{when(entries[0]['date'])}</lastBuildDate>" if entries else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n<channel>\n'
        f"<title>{esc(site['title'])}</title><link>{esc(base)}/</link><description>{esc(site['description'])}</description>"
        f'<language>en</language>{last}\n<atom:link href="{esc(base)}/feed.xml" rel="self" type="application/rss+xml"/>\n'
        f"{items}</channel>\n</rss>\n"
    )


def sitemap(ctx, lastmod):
    urls = "".join(f"<url><loc>{esc(ctx['base'] + p)}</loc><lastmod>{lastmod}</lastmod></url>\n" for p in ["/"] + ctx["sitemap"])
    return f'<?xml version="1.0" encoding="utf-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'


def og_text(x, y, text, size, fill, weight=400, mono=False, anchor="start"):
    fam = "Menlo, monospace" if mono else "Helvetica Neue, Helvetica, Arial, sans-serif"
    return f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{esc(text)}</text>'


def og_svg(kicker, lines, sub, stats, foot):
    W, H = 1200, 630
    ink, ink2, muted, line, accent = "#0b0b0b", "#52514e", "#898781", "#e1e0d9", "#2a78d6"
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="#fcfcfb"/>',
        f'<rect width="{W}" height="10" fill="{accent}"/>',
        f'<rect x="72" y="62" width="24" height="24" rx="6" fill="{accent}"/>',
        og_text(110, 83, "llm-benches", 26, ink, 600, True),
        og_text(1128, 83, kicker, 21, muted, 500, True, "end"),
    ]
    longest = max(len(s) for s in lines)
    size = min(84 if len(lines) == 1 else 64, int(1056 / max(1, longest * 0.56)))
    y = 150 + size
    for i, s in enumerate(lines):
        if i:
            y += int(size * 1.12)
        out.append(og_text(72, y, s, size, ink, 700))
    if sub:
        out.append(og_text(72, y + 54, sub, 28, ink2))
    if stats:
        n, gap, top, h = len(stats), 14, 420, 124
        w = (1056 - gap * (n - 1)) / n
        vs = min([46] + [int((w - 44) / max(1, len(v) * 0.62)) for _, v in stats])
        for i, (label, value) in enumerate(stats):
            x = 72 + i * (w + gap)
            out.append(f'<rect x="{x:.1f}" y="{top}" width="{w:.1f}" height="{h}" rx="14" fill="#ffffff" stroke="{line}" stroke-width="2"/>')
            out.append(og_text(f"{x + 22:.1f}", top + 40, label, 22, muted))
            out.append(og_text(f"{x + 22:.1f}", top + 96, value, vs, ink, 700, True))
    out.append(og_text(72, 596, foot, 22, muted, 400, True))
    out.append("</svg>")
    return "\n".join(out)


def render_og(svg, rel):
    if not RSVG:
        return None
    key = hashlib.sha256(svg.encode()).hexdigest()[:20]
    OG_CACHE.mkdir(parents=True, exist_ok=True)
    cached = OG_CACHE / f"{key}.png"
    if not cached.exists():
        tmp = OG_CACHE / f"{key}.tmp"
        subprocess.run([RSVG, "-w", "1200", "-h", "630", "-o", str(tmp)], input=svg.encode(), check=True)
        tmp.replace(cached)
    dest = OUT / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(cached, dest)
    return "/" + rel


def og_meta(base, og):
    if not og:
        return '<meta name="twitter:card" content="summary">'
    url = esc(base + og)
    return (
        f'<meta property="og:image" content="{url}">\n<meta property="og:image:width" content="1200">\n'
        f'<meta property="og:image:height" content="630">\n<meta name="twitter:card" content="summary_large_image">\n'
        f'<meta name="twitter:image" content="{url}">'
    )


CC_BY = "https://creativecommons.org/licenses/by/4.0/"
TOP_PAIRS = 4
MIN_PAIR_RUN = 5


def ld_script(obj):
    text = json.dumps(obj, ensure_ascii=True, separators=(",", ":")).replace("</", "<\\/")
    return f'<script type="application/ld+json">{text}</script>'


def crumbs_ld(base, items):
    return {
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": [{"@type": "ListItem", "position": i + 1, "name": n, "item": base + p} for i, (n, p) in enumerate(items)],
    }


def dataset_ld(ctx, name, description, path, version, files, measured, keywords, technique):
    site, base = ctx["site"], ctx["base"]
    return {
        "@context": "https://schema.org", "@type": "Dataset",
        "name": name, "description": description, "url": base + path,
        "version": version, "datePublished": version,
        "license": CC_BY, "isAccessibleForFree": True,
        "creator": {"@type": "Person", "name": site["author"], "url": site["author_url"]},
        "keywords": keywords, "measurementTechnique": technique, "variableMeasured": measured,
        "distribution": [{"@type": "DataDownload", "encodingFormat": fmt, "contentUrl": base + p} for p, fmt in files],
    }


def indexable_pairs(bench):
    keep = set()
    for arm in bench["arms"]:
        done = [m for m in arm["models"] if m["complete"]]
        if len(done) < MIN_PAIR_RUN:
            continue
        top = done[:TOP_PAIRS]
        keep.update(vs_key(p["id"], q["id"]) for i, p in enumerate(top) for q in top[i + 1:])
    return keep


def head_extra(robots, blocks):
    out = [f'<meta name="robots" content="{robots}">'] if robots else []
    return "\n".join(out + [ld_script(b) for b in blocks])


def write_page(ctx, path, title, description, body, og=None, crumbs=None, jsonld=(), robots=None):
    base = ctx["base"]
    rel = path.strip("/")
    standalone = rel.endswith(".html")
    blocks = list(jsonld)
    if crumbs:
        blocks.append(crumbs_ld(base, [("llm-benches", "/")] + crumbs))
    page = ctx["page_tpl"].substitute(
        page_title=esc(title),
        page_description=esc(description),
        canonical=esc(base + path),
        canonical_link="" if standalone else f'<link rel="canonical" href="{esc(base + path)}">',
        og_tags=og_meta(base, og),
        head_extra=head_extra(robots, blocks),
        body=body,
        **ctx["common"],
    )
    dest = OUT / rel if standalone else OUT / rel / "index.html"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(page)
    if not robots and not standalone:
        ctx["sitemap"].append(path)


def not_found_page(ctx):
    body = """
<section class="hero wrap page-hero">
  <p class="eyebrow">404</p>
  <h1>Page not found</h1>
  <p class="lead">Nothing lives at this address. Model pages are under <a href="/models/">/models/</a>, pairwise comparisons under <a href="/compare/">/compare/</a>.</p>
  <p class="fine"><a href="/">Benchmark results</a> &middot; <a href="/models/">All models</a> &middot; <a href="/overall/">Overall index</a> &middot; <a href="/compare/">Head to head</a></p>
</section>"""
    write_page(ctx, "/404.html", "Page not found - LLM Benches", "This page does not exist on LLM Benches.", body, ctx["og_home"], robots="noindex")


def badge_text(arm, m):
    if not m["complete"]:
        return "partial run", "#898781"
    rank, n = run_rank(arm, m)
    return f'F1 {f1(m):.2f} · #{rank}/{n} {arm["id"]}', "#2a78d6"


def badge_svg(label, msg, color):
    cw = 6.8
    lw, rw = round(len(label) * cw + 12), round(len(msg) * cw + 12)
    W = lw + rw
    t = esc(f"{label}: {msg}")

    def txt(x, s):
        return f'<text x="{x:.1f}" y="15" fill="#010101" fill-opacity=".3">{esc(s)}</text><text x="{x:.1f}" y="14">{esc(s)}</text>'

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="20" role="img" aria-label="{t}"><title>{t}</title>'
        '<linearGradient id="s" x2="0" y2="100%"><stop offset="0" stop-color="#bbb" stop-opacity=".1"/><stop offset="1" stop-opacity=".1"/></linearGradient>'
        f'<clipPath id="r"><rect width="{W}" height="20" rx="3" fill="#fff"/></clipPath>'
        f'<g clip-path="url(#r)"><rect width="{lw}" height="20" fill="#555"/><rect x="{lw}" width="{rw}" height="20" fill="{color}"/>'
        f'<rect width="{W}" height="20" fill="url(#s)"/></g>'
        '<g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">'
        f"{txt(lw / 2, label)}{txt(lw + rw / 2, msg)}</g></svg>\n"
    )


def pairs_doc(bench, pairs, generated):
    runs = {}
    for (aid, bid_), entries in sorted(pairs.items()):
        for e in entries:
            t = e["test"]
            runs.setdefault(e["arm"]["id"], []).append({
                "a": aid, "b": bid_, "f1_a": e["a"]["recon"]["f1"], "f1_b": e["b"]["recon"]["f1"],
                "f1_diff": t["diff"], "f1_diff_ci95": t["ci95"], "verdict": t["verdict"],
                "cost_per_1k_tasks_usd_a": round(per_1k(e["a"]), 2), "cost_per_1k_tasks_usd_b": round(per_1k(e["b"]), 2),
            })
    return {
        "schema": SCHEMA,
        "generated_at": generated,
        "benchmark": bench["id"],
        "test": "F1 difference a - b, 95% percentile interval over 4000 independent bootstrap draws per model (cases resampled). verdict: 'a' or 'b' when the interval excludes zero, 'tie' when it does not, null when no interval exists. Pairs cover complete models within one run.",
        "runs": runs,
    }


def model_docs(bench, cat, pairs, rows, generated, base):
    rowmap = {(r["run"], r["id"]): r for r in rows}
    out = {}
    for mid, e in cat.items():
        runs = []
        for arm, m in e["runs"]:
            row = dict(rowmap[(arm["id"], mid)])
            row["rank"], row["ranked_of"] = run_rank(arm, m)
            h2h = []
            if m["complete"]:
                for x in arm["models"]:
                    if x is m or not x["complete"]:
                        continue
                    en = pair_in(pairs, arm, m, x)
                    t = en["test"]
                    s = 1 if en["a"] is m else -1
                    ci = sorted([round(s * t["ci95"][0], 4), round(s * t["ci95"][1], 4)]) if t["ci95"] else None
                    h2h.append({"vs": x["id"], "f1_diff": round(s * t["diff"], 4), "f1_diff_ci95": ci,
                                "verdict": verdict_for(en, m), "page": base + vs_url(mid, x["id"])})
            row["head_to_head"] = h2h
            runs.append(row)
        arm0, m0 = e["primary"]
        msg, color = badge_text(arm0, m0)
        out[f"models/{mid}.json"] = {
            "schema": SCHEMA, "generated_at": generated, "benchmark": bench["id"],
            "id": mid, "model": e["name"], "vendor": e["vendor"], "openrouter": e["openrouter"],
            "page": base + model_url(mid), "badge": f"{base}/badges/{mid}.svg",
            "verdicts": "ahead / behind: the F1 interval of the difference excludes zero at 95%; tie: it does not.",
            "runs": runs,
        }
        out[f"badges/{mid}.json"] = {"schemaVersion": 1, "label": bench["id"], "message": msg, "color": color.lstrip("#"), "cacheSeconds": 3600}
    return out


def freeze(doc, bid, version):
    name = f"{bid}@{version}.json"
    frozen = DATA / "archive" / name
    snap = {k: v for k, v in doc.items() if k != "generated_at"}
    snap["version"] = version
    text = json.dumps(snap, indent=2, ensure_ascii=True) + "\n"
    if not frozen.exists():
        frozen.parent.mkdir(parents=True, exist_ok=True)
        with open(frozen, "x") as f:
            f.write(text)
        print(f"froze {frozen.relative_to(ROOT)}")
    elif frozen.read_text() != text:
        print(f"warning: {name} no longer matches the current data; publish a new version instead of editing the frozen file")
    (OUT / "archive").mkdir(exist_ok=True)
    shutil.copyfile(frozen, OUT / "archive" / name)
    return name, hashlib.sha256(frozen.read_bytes()).hexdigest()


def render_picker(bench):
    opts = "".join(
        f'<option value="{esc(a["id"])}"{" selected" if i == 0 else ""}>{esc(a["label"])} ({esc(a["id"])})</option>'
        for i, a in enumerate(bench["arms"]) if any(m["complete"] for m in a["models"])
    )
    return f"""
<form class="picker-form" id="picker" data-models="{API}/models.json" data-pairs="{API}/pairs.json">
  <label><span>Run</span><select name="run">{opts}</select></label>
  <label><span>Budget per 1,000 tasks, USD</span><input name="budget" type="number" min="0" step="any" inputmode="decimal" placeholder="No limit"></label>
  <label><span>Max false alarms, %</span><input name="fa" type="number" min="0" max="100" step="1" value="25" inputmode="numeric"></label>
  <label class="check"><input type="checkbox" name="strict"><span>Use the upper end of the 95% interval for false alarms</span></label>
</form>
<div class="picker-out" id="picker-out" aria-live="polite"><p class="fine">Loading models.json&hellip;</p></div>
<noscript><p class="fine">The picker needs JavaScript. The same data is in <a href="{API}/models.json">models.json</a>.</p></noscript>"""


MIN_GROUP = 5
MIN_FAMILIES = 2
OUTPUT_WEIGHT = 3
KIND_ORDER = {"official-leaderboard": 0, "independent-eval": 1, "vendor-card": 2}
INDEXES = [("overall", "Overall", None), ("coding", "Coding", "coding"), ("general", "General", "general")]
SECFIX_FAMILY = {
    "id": "secfix",
    "name": "Security bug fixing (secfix-v2, this site)",
    "short": "secfix",
    "group": "coding",
    "unit": "f1",
    "url": "/",
}
NOT_USED = [{
    "name": "Artificial Analysis Intelligence Index",
    "url": "https://artificialanalysis.ai/",
    "reason": "Its terms do not allow republishing the numbers, so it is not part of this index and none of its data is here. Look it up at the source.",
}]
OVERALL_CAVEATS = [
    "A percentile is a rank among the models listed here, not a score on the benchmark. Adding or removing a model can move every percentile.",
    "Models are scored on different subsets of benchmarks. Compare the family count before comparing two indexes.",
    "External numbers come from their publishers with different harnesses, agents and reasoning settings. Only the secfix family was run here.",
    "A dated snapshot (for example DeepSeek V4 Pro 0813) is listed as its own model with its own OpenRouter price. A leaderboard row for an undated name counts for the model that name points to on OpenRouter.",
    "There is no confidence interval on the index. Treat gaps of a few points as noise.",
    "Price is the OpenRouter list price per token, not the cost of a task: models that think longer cost more than the price suggests.",
]


def slug(name):
    return re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-")


def vkey(v):
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.findall(r"\d+|[a-z]+", (v or "").lower()))


def midrank_pct(values):
    order = sorted(values)
    n = len(order)
    return [(bisect.bisect_left(order, v) + bisect.bisect_right(order, v) - 1) / 2 / (n - 1) * 100 for v in values]


def row_pref(r):
    return (KIND_ORDER.get(r.get("source_kind"), 9), -r["score"])


def ordered_versions(fam, present):
    pref = [v for v in fam.get("versions") or [] if v in present]
    return pref + sorted((v for v in present if v not in pref), key=vkey, reverse=True)


def host_of(url):
    host = urllib.parse.urlparse(url or "").netloc.lower()
    return host[4:] if host.startswith("www.") else host


def norm_name(s):
    return re.sub(r"[^a-z0-9.]+", " ", (s or "").lower()).strip()


class Registry:
    def __init__(self):
        self.overrides = json.loads((DATA / "models.json").read_text())["models"]
        snaps = sorted((DATA / "external").glob("openrouter-*.json"))
        self.openrouter = json.loads(snaps[-1].read_text()) if snaps else {"models": {}, "date": None, "source": None}
        self.by_name = {}
        for s, m in self.openrouter["models"].items():
            if not s.endswith(":free"):
                self.by_name.setdefault(norm_name(m["name"]), []).append(s)
        self.by_slug = {o["openrouter"]: n for n, o in self.overrides.items() if o.get("openrouter")}

    def name_for(self, row):
        s = row.get("openrouter")
        if s:
            return self.by_slug.get(s) or (self.openrouter["models"].get(s) or {}).get("name") or row.get("model")
        return row.get("model")

    def resolve(self, name):
        o = self.overrides.get(name, {})
        if "openrouter" in o:
            s = o["openrouter"]
        else:
            hits = self.by_name.get(norm_name(name), [])
            s = hits[0] if len(hits) == 1 else None
        m = self.openrouter["models"].get(s or "") or {}
        return {"vendor": o.get("vendor") or m.get("vendor"), "openrouter": s, "canonical": o.get("canonical"), "price": m,
                "matched": "manual" if name in self.overrides else "auto" if s else None}


def load_scores():
    path = DATA / "external" / "scores.json"
    return json.loads(path.read_text()) if path.exists() else {"version": None, "families": [], "sources": {}, "rows": []}


def usable_rows(scores, reg):
    sources = scores.get("sources", {})
    fams = {f["id"] for f in scores.get("families", [])}
    out, dropped = [], {}
    for r in scores.get("rows", []):
        host = host_of(r.get("source_url"))
        src = sources.get(host)
        reason = None
        if not reg.name_for(r):
            reason = "no model name"
        elif r.get("bench") not in fams:
            reason = "unknown family"
        elif not src:
            reason = f"source {host} has no terms review"
        elif src.get("verdict") == "no":
            reason = f"source {host} terms: no"
        elif r.get("source_kind") == "vendor-card":
            reason = "vendor-reported"
        elif not isinstance(r.get("score"), (int, float)):
            reason = "no numeric score"
        if reason:
            dropped[reason] = dropped.get(reason, 0) + 1
        else:
            out.append(dict(r, model=reg.name_for(r)))
    for reason, n in sorted(dropped.items()):
        print(f"overall: dropped {n} row(s): {reason}")
    return out


def secfix_scores(bench, base):
    out = {}
    for arm in bench["arms"]:
        done = [m for m in arm["models"] if m["complete"]]
        if len(done) < MIN_GROUP:
            continue
        for m, p in zip(done, midrank_pct([f1(m) for m in done])):
            if m["name"] in out:
                continue
            out[m["name"]] = {
                "version": arm["id"], "value": m["recon"]["f1"], "unit": "f1", "percentile": round(p, 1), "group_n": len(done),
                "variant": "thinking off, OpenRouter", "source_url": f"{base}/models/{m['id']}/#run-{arm['id']}", "source_kind": "this-site",
                "published": bench["date"],
            }
    return out


def family_scores(rows, fam):
    fid = fam["id"]
    by_version = {}
    for r in rows:
        if r["bench"] != fid:
            continue
        cur = by_version.setdefault(r.get("version") or "", {})
        if r["model"] not in cur or row_pref(r) < row_pref(cur[r["model"]]):
            cur[r["model"]] = r
    groups = {}
    for ver, picked in by_version.items():
        if len(picked) < MIN_GROUP:
            continue
        names = list(picked)
        groups[ver] = dict(zip(names, midrank_pct([picked[n]["score"] for n in names])))
    out = {}
    for ver in ordered_versions(fam, groups):
        for name, p in groups[ver].items():
            if name in out:
                continue
            r = by_version[ver][name]
            out[name] = {
                "version": ver or None, "value": r["score"], "unit": r.get("unit"), "percentile": round(p, 1), "group_n": len(groups[ver]),
                "variant": r.get("variant"), "source_url": r["source_url"], "source_kind": r.get("source_kind"), "published": r.get("published"),
            }
    versions = [{"version": v or None, "models": len(by_version[v]), "used": v in groups} for v in ordered_versions(fam, by_version)]
    return out, versions


def blended(p):
    if not p or p.get("input_usd_per_m") is None or p.get("output_usd_per_m") is None:
        return None
    return round(p["input_usd_per_m"] + OUTPUT_WEIGHT * p["output_usd_per_m"], 4)


def index_front(models, key):
    pts = sorted(
        (m for m in models if m["indexes"][key]["score"] is not None and (m["price"]["blended_usd"] or 0) > 0),
        key=lambda m: (m["price"]["blended_usd"], -m["indexes"][key]["score"]),
    )
    front, best = [], -1.0
    for m in pts:
        if m["indexes"][key]["score"] > best:
            front.append(m)
            best = m["indexes"][key]["score"]
    return front


def overall_doc(bench, cat, site, generated):
    base = site["url"].rstrip("/")
    reg = Registry()
    scores = load_scores()
    rows = usable_rows(scores, reg)
    families = [dict(SECFIX_FAMILY, url=base + "/")]
    per_family = {"secfix": secfix_scores(bench, base)}
    versions = {"secfix": [{"version": a["id"], "models": sum(1 for m in a["models"] if m["complete"]),
                            "used": sum(1 for m in a["models"] if m["complete"]) >= MIN_GROUP} for a in bench["arms"]]}
    for fam in scores.get("families", []):
        per_family[fam["id"]], versions[fam["id"]] = family_scores(rows, fam)
        families.append({k: fam.get(k) for k in ("id", "name", "short", "group", "unit", "url", "note")})
    for fam in families:
        taken = {sc["version"] for sc in per_family[fam["id"]].values()}
        fam["versions"] = [dict(v, used=v["version"] in taken) for v in versions[fam["id"]]]
        fam["models_scored"] = len(per_family[fam["id"]])
    group_of = {f["id"]: f["group"] for f in families}
    cat_ids = {e["name"]: e["id"] for e in cat.values()}
    names = sorted({n for fs in per_family.values() for n in fs}, key=str.lower)
    unmatched = []
    models = []
    for name in names:
        info = reg.resolve(name)
        if info["matched"] is None:
            unmatched.append(name)
        mid = cat_ids.get(name) or slug(name)
        fams = {fid: per_family[fid][name] for fid in per_family if name in per_family[fid]}
        indexes = {}
        for key, _, grp in INDEXES:
            used = [fid for fid in fams if grp is None or group_of[fid] == grp]
            ok = len(used) >= MIN_FAMILIES
            indexes[key] = {
                "score": round(sum(fams[f]["percentile"] for f in used) / len(used), 1) if ok else None,
                "families": len(used),
            }
        pr = info["price"]
        models.append({
            "id": mid,
            "model": name,
            "vendor": info["vendor"],
            "openrouter": info["openrouter"],
            "canonical": info["canonical"],
            "matched": info["matched"],
            "page": f"{base}/models/{mid}/" if name in cat_ids else None,
            "indexes": indexes,
            "price": {
                "input_usd_per_m": pr.get("input_usd_per_m"),
                "output_usd_per_m": pr.get("output_usd_per_m"),
                "blended_usd": blended(pr),
                "context": pr.get("context"),
            },
            "scores": fams,
        })
    if unmatched:
        print(f"overall: no OpenRouter match for {len(unmatched)} model(s): {', '.join(unmatched)}; add them to data/models.json")
    fronts = {key: [m["id"] for m in index_front(models, key)] for key, _, _ in INDEXES}
    for m in models:
        m["pareto"] = {key: m["id"] in ids for key, ids in fronts.items()}
    models.sort(key=lambda m: (m["indexes"]["overall"]["score"] is None, -(m["indexes"]["overall"]["score"] or 0), m["model"].lower()))
    src_list = [{"host": h, **s} for h, s in sorted(scores.get("sources", {}).items())]
    return {
        "schema": SCHEMA,
        "generated_at": generated,
        "version": scores.get("version"),
        "scope": "A cross-benchmark index for the models on this site: our security bug-fix runs plus public coding and reasoning leaderboards, turned into percentiles and averaged.",
        "method": {
            "percentile": f"Within each benchmark family and version, models are ranked by score among the models listed here; percentile = midrank / (n - 1) * 100, ties share a midrank. A version counts only with at least {MIN_GROUP} models.",
            "row_choice": "A version is one published table: one benchmark release from one publisher. When a model has several rows in it (agents, reasoning settings), the best score counts, as on the leaderboards themselves. Vendor-reported numbers are not used: each vendor picks its own scaffold and settings.",
            "version_choice": "Each model uses the first version in the family's preference order that has enough models: the official leaderboard first, then independent evaluators, newest release first. Versions are never mixed inside one percentile.",
            "secfix": f"Percentile of F1 among complete models in the model's first run with at least {MIN_GROUP} complete models. Runs used different harness revisions, so each run is its own group.",
            "indexes": {key: (f"Mean percentile over every family the model has, at least {MIN_FAMILIES}." if grp is None else f"Mean percentile over the {grp} families the model has, at least {MIN_FAMILIES}: " + ", ".join(f["id"] for f in families if f["group"] == grp) + ".") for key, _, grp in INDEXES},
            "price": f"blended_usd = input + {OUTPUT_WEIGHT} x output, OpenRouter list prices in USD per million tokens on {reg.openrouter.get('date')}.",
            "pareto": "Per index: sorted by blended price, a model is on the frontier when no cheaper model has a higher index.",
            "min_group": MIN_GROUP,
            "min_families": MIN_FAMILIES,
            "output_weight": OUTPUT_WEIGHT,
        },
        "license": "Index values and secfix numbers: CC BY 4.0. Third-party scores stay under their publishers' terms; each row links its source.",
        "caveats": OVERALL_CAVEATS,
        "not_used": NOT_USED + scores.get("not_used", []),
        "families": families,
        "sources": src_list,
        "prices": {"source": reg.openrouter.get("source"), "date": reg.openrouter.get("date")},
        "ids": "openrouter is the OpenRouter slug; canonical is the models.dev canonical id where known; matched is manual when the slug comes from data/models.json in the source repository and auto when it comes from an exact name match in the OpenRouter model list.",
        "models": models,
        "pareto": fronts,
    }


OVERALL_CSV_HEAD = ["model", "id", "vendor", "openrouter", "canonical", "overall", "overall_families", "coding", "coding_families",
                    "general", "general_families", "blended_usd", "input_usd_per_m", "output_usd_per_m", "pareto_overall"]


def overall_csv(doc):
    fids = [f["id"] for f in doc["families"]]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(OVERALL_CSV_HEAD + [x for fid in fids for x in (f"{fid}_value", f"{fid}_version", f"{fid}_percentile")])
    for m in doc["models"]:
        ix, pr = m["indexes"], m["price"]
        row = [m["model"], m["id"], m["vendor"], m["openrouter"], m["canonical"],
               ix["overall"]["score"], ix["overall"]["families"], ix["coding"]["score"], ix["coding"]["families"],
               ix["general"]["score"], ix["general"]["families"], pr["blended_usd"], pr["input_usd_per_m"], pr["output_usd_per_m"],
               m["pareto"]["overall"]]
        for fid in fids:
            s = m["scores"].get(fid) or {}
            row += [s.get("value"), s.get("version"), s.get("percentile")]
        w.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


ROLES_SCHEMA = 1
ROLES_VALUE_MIN = 70
ROLES_CHEAP_MIN = 50
ROLES_CANDIDATES = 5
RANKINGS = [
    ("coding", "coding", None, "desc", "Highest coding index; ties go to the lower price."),
    ("reasoning", "overall", None, "desc", "Highest overall index; ties go to the lower price."),
    ("coding_value", "coding", ROLES_VALUE_MIN, "price", f"Coding index of at least {ROLES_VALUE_MIN}, cheapest first."),
    ("reasoning_value", "overall", ROLES_VALUE_MIN, "price", f"Overall index of at least {ROLES_VALUE_MIN}, cheapest first."),
    ("cheap", "coding", ROLES_CHEAP_MIN, "price", f"Coding index of at least {ROLES_CHEAP_MIN}, cheapest first."),
]
PROFILES = {
    "quality": ("The strongest model per lane, whatever it costs.",
                {"default": "coding", "impl": "coding", "smol": "cheap", "slow": "reasoning", "plan": "reasoning"}),
    "value": ("Good enough per lane at the lowest price.",
              {"default": "coding_value", "impl": "coding_value", "smol": "cheap", "slow": "reasoning_value", "plan": "reasoning_value"}),
}
ROLE_LANES = {
    "default": "main conversation", "impl": "writes code", "smol": "cheap extraction and scaffolding",
    "slow": "long reasoning", "plan": "planning",
}


def roles_candidate(m, base):
    ix = m["indexes"]
    return {
        "model": m["model"], "id": m["id"], "vendor": m["vendor"],
        "ref": f"openrouter/{m['openrouter']}", "openrouter": m["openrouter"], "canonical": m.get("canonical"),
        "index": {k: ix[k]["score"] for k in ("overall", "coding", "general")},
        "families": {k: ix[k]["families"] for k in ("overall", "coding", "general")},
        "price_blended_usd": m["price"]["blended_usd"],
        "page": m["page"] or f"{base}/overall/",
    }


def roles_doc(ov, base, generated):
    pool = [m for m in ov["models"] if m["openrouter"] and m["price"]["blended_usd"] is not None]
    rankings = {}
    for rid, key, floor, order, rule in RANKINGS:
        rows = [m for m in pool if m["indexes"][key]["score"] is not None and (floor is None or m["indexes"][key]["score"] >= floor)]
        if order == "desc":
            rows.sort(key=lambda m: (-m["indexes"][key]["score"], m["price"]["blended_usd"]))
        else:
            rows.sort(key=lambda m: (m["price"]["blended_usd"], -m["indexes"][key]["score"]))
        rankings[rid] = {"index": key, "rule": rule, "candidates": [roles_candidate(m, base) for m in rows[:ROLES_CANDIDATES]]}
    return {
        "schema": ROLES_SCHEMA,
        "generated_at": generated,
        "data_version": ov["version"],
        "source": f"{base}{API}/overall.json",
        "scope": "Model roles for coding agents, picked from the cross-benchmark index (coding and overall percentiles) and OpenRouter list prices. Indexes are relative to the models listed on this site.",
        "refs": "ref is openrouter/<OpenRouter slug>, the form omp and opencode use for OpenRouter; canonical is the models.dev id when known.",
        "price": ov["method"]["price"],
        "roles": ROLE_LANES,
        "rankings": rankings,
        "profiles": {name: {"description": d, "roles": r} for name, (d, r) in PROFILES.items()},
        "client": f"{base}/cli/llm-benches.mjs",
    }


def fmt_price(x):
    if x is None:
        return "-"
    return f"${x:,.0f}" if x >= 100 else f"${x:,.1f}" if x >= 10 else f"${x:,.2f}"


def overall_tip(doc, m, key):
    ix = m["indexes"]
    rows = [[label, f'{ix[k]["score"]:.1f} ({ix[k]["families"]} benchmarks)' if ix[k]["score"] is not None else f'- ({ix[k]["families"]})'] for k, label, _ in INDEXES]
    rows.append(["Price, in + 3 x out", fmt_price(m["price"]["blended_usd"]) + " per M"])
    return rows


def render_overall_chart(doc, key, label):
    pts = [m for m in doc["models"] if m["indexes"][key]["score"] is not None and (m["price"]["blended_usd"] or 0) > 0]
    if len(pts) < 2:
        return ""
    for m in pts:
        m["name"] = m["model"]
    W, H = 720, 380
    ml, mr, mt, mb = 52, 28, 18, 46
    xs = [m["price"]["blended_usd"] for m in pts]
    lo, hi = min(xs) / 1.6, max(xs) * 1.6
    pw, ph = W - ml - mr, H - mt - mb
    front = set(doc["pareto"][key])

    def X(v):
        return ml + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * pw

    def Y(v):
        return mt + ph - v / 100 * ph

    def pos(m):
        return X(m["price"]["blended_usd"]), Y(m["indexes"][key]["score"])

    cid = f"ov-{key}"
    out = svg_open(cid, W, H, f"{label} index against OpenRouter price")
    for y in range(0, 101, 20):
        yy = Y(y)
        out.append(f'<line class="{"axis" if y == 0 else "grid"}" x1="{ml}" x2="{W - mr}" y1="{yy:.1f}" y2="{yy:.1f}"/>')
        out.append(f'<text class="tick" x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end">{y}</text>')
    for t in nice_log_ticks(lo, hi):
        xx = X(t)
        out.append(f'<line class="grid" x1="{xx:.1f}" x2="{xx:.1f}" y1="{mt}" y2="{mt + ph}"/>')
        out.append(f'<text class="tick" x="{xx:.1f}" y="{mt + ph + 18}" text-anchor="middle">{esc(fmt_tick(t))}</text>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 6}" text-anchor="middle">Price: input + 3 x output, USD per million tokens, log scale</text>')
    out.append(f'<text class="axis-label" x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">{esc(label)} index, mean percentile</text>')
    line = sorted((m for m in pts if m["id"] in front), key=lambda m: m["price"]["blended_usd"])
    if len(line) > 1:
        out.append('<polyline class="frontier" points="' + " ".join(f"{pos(m)[0]:.1f},{pos(m)[1]:.1f}" for m in line) + '"/>')
    for m in sorted(pts, key=lambda m: m["id"] in front):
        x, y = pos(m)
        out.append(f'<circle class="pt {"pt-front" if m["id"] in front else "pt-dom"}" cx="{x:.1f}" cy="{y:.1f}" r="5"/>')
    out.extend(place_labels(pts, pos, lambda m: m["id"] in front, (ml - 6, mt, W - 4, mt + ph)))
    for m in pts:
        x, y = pos(m)
        s = m["indexes"][key]["score"]
        title = m["model"] + ("  -  Pareto" if m["id"] in front else "")
        aria = f'{m["model"]}: {label.lower()} index {s:.1f}, price {fmt_price(m["price"]["blended_usd"])}'
        out.append(f'<circle class="hit" cx="{x:.1f}" cy="{y:.1f}" r="13" tabindex="0" aria-label="{esc(aria)}" {tip_attr(title, overall_tip(doc, m, key))}/>')
    out.append("</svg>")
    for m in pts:
        m.pop("name", None)
    return "\n".join(out)


def overall_page(ctx, doc, archive):
    fams = doc["families"]
    scored = [m for m in doc["models"] if m["indexes"]["overall"]["score"] is not None]
    tabs, panels = [], []
    for i, (key, label, _) in enumerate(INDEXES):
        chart = render_overall_chart(doc, key, label)
        if not chart:
            continue
        sel = "true" if not tabs else "false"
        n = sum(1 for m in doc["models"] if m["indexes"][key]["score"] is not None)
        tabs.append(f'<button type="button" role="tab" id="tab-{key}" aria-controls="run-{key}" aria-selected="{sel}" data-run="{key}">{esc(label)}<span class="tab-n">{n}</span></button>')
        panels.append(f"""
<section class="run" role="tabpanel" id="run-{key}" aria-labelledby="tab-{key}" data-run="{key}">
  <p class="run-blurb">{esc(doc["method"]["indexes"][key])}</p>
  <figure class="chart">
    <figcaption>
      <span class="chart-title">{esc(label)} index vs price</span>
      <span class="legend"><svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line"/><circle cx="11" cy="5" r="4" class="key-front"/></svg>Pareto frontier <svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Dominated</span>
    </figcaption>
    {chart}
  </figure>
</section>""")
    head = (
        '<th scope="col" class="text"><button type="button" class="sort" data-type="text">Model</button></th>'
        + "".join(f'<th scope="col" class="num"><button type="button" class="sort" data-type="num">{esc(label)}</button></th>' for _, label, _ in INDEXES)
        + '<th scope="col" class="num" title="input + 3 x output, USD per million tokens"><button type="button" class="sort" data-type="num">Price</button></th>'
        + "".join(f'<th scope="col" class="num" title="{esc(f["name"])}"><button type="button" class="sort" data-type="num">{esc(f["short"])}</button></th>' for f in fams)
    )
    body_rows = []
    for m in doc["models"]:
        name = f'<a class="mname" href="{model_url(m["id"])}">{esc(m["model"])}</a>' if m["page"] else f'<span class="mname">{esc(m["model"])}</span>'
        tag = '<span class="tag tag-front">Pareto</span>' if m["pareto"]["overall"] else ""
        cells = [f'<th scope="row" class="text" data-v="{esc(m["model"].lower())}"><div class="model">{name}<span class="vendor">{esc(vlabel(m["vendor"]))}</span></div><div class="tags">{tag}</div></th>']
        for key, _, _ in INDEXES:
            ix = m["indexes"][key]
            if ix["score"] is None:
                cells.append(f'<td class="num" data-v="-1" title="{ix["families"]} of {MIN_FAMILIES} required benchmark families"><span class="of">- &middot;{ix["families"]}</span></td>')
            else:
                cells.append(f'<td class="num" data-v="{ix["score"]:.1f}">{ix["score"]:.1f}<span class="of"> &middot;{ix["families"]}</span></td>')
        b = m["price"]["blended_usd"]
        cells.append(f'<td class="num" data-v="{b if b is not None else 1e9}">{esc(fmt_price(b))}</td>')
        for f in fams:
            s = m["scores"].get(f["id"])
            if not s:
                cells.append('<td class="num" data-v="-1"></td>')
                continue
            val = f'{s["value"]:.3f}' if s["unit"] == "f1" else f'{s["value"]:.0f}' if s["unit"] == "elo" else f'{s["value"]:.1f}'
            tip = f'{f["name"]} {s["version"] or ""}: {val}{"%" if s["unit"] == "percent" else ""}, percentile {s["percentile"]:.0f} of {s["group_n"]} models'
            cells.append(f'<td class="num" data-v="{s["percentile"]:.1f}" title="{esc(tip)}"><a href="{esc(s["source_url"])}" rel="noopener">{val}</a><span class="of"> p{s["percentile"]:.0f}</span></td>')
        body_rows.append(f'<tr>{"".join(cells)}</tr>')
    fam_rows = []
    for f in fams:
        used = ", ".join(v["version"] or "unversioned" for v in f["versions"] if v["used"]) or "none yet"
        fam_rows.append(
            f'<tr><th scope="row" class="text"><a href="{esc(f["url"])}" rel="noopener">{esc(f["name"])}</a></th>'
            f'<td class="text">{esc(f["group"])}</td><td class="text">{esc(used)}</td><td class="num">{f["models_scored"]}</td></tr>'
        )
    src_rows = "".join(
        f'<tr><th scope="row" class="text"><a href="{esc(s.get("terms_url") or s.get("url") or "")}" rel="noopener">{esc(s.get("name") or s["host"])}</a></th>'
        f'<td class="text">{esc(s.get("verdict"))}</td><td class="text">{esc(" ".join(x for x in (f'"{s["quote"]}"' if s.get("quote") else "", s.get("note") or "") if x))}</td></tr>'
        for s in doc["sources"]
    )
    src_block = ""
    if src_rows:
        src_block = f"""
  <h3>Sources and their terms</h3>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Sources and their republishing terms</caption>
  <thead><tr><th scope="col">Source</th><th scope="col">Republishing</th><th scope="col">From its terms</th></tr></thead><tbody>{src_rows}</tbody></table></div>"""
    not_used = "".join(f'<li><a href="{esc(x["url"])}" rel="noopener">{esc(x["name"])}</a>: {esc(x["reason"])}</li>' for x in doc["not_used"])
    caveats = "".join(f"<li>{esc(c)}</li>" for c in doc["caveats"])
    chart_block = ""
    if tabs:
        chart_block = f"""
<section class="wrap block results" aria-label="Index against price">
  <div class="tabs" role="tablist" aria-label="Indexes">{"".join(tabs)}</div>
  {"".join(panels)}
</section>"""
    arch = f' Cite the frozen copy: <a href="{esc(archive)}">{esc(archive.rsplit("/", 1)[-1])}</a>.' if archive else ""
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Overall</p>
  <p class="eyebrow">Overall &middot; {len(fams)} benchmark families{f" &middot; as of {esc(doc['version'])}" if doc["version"] else ""}</p>
  <h1>One index across benchmarks</h1>
  <p class="lead">Our security bug-fix runs plus public coding and reasoning leaderboards. Each score becomes a percentile among the models listed here, and the index is the mean of those percentiles. {len(scored)} of {len(doc["models"])} models have at least {MIN_FAMILIES} benchmark families.</p>
  <p class="fine">Data: <a href="/api/v1/overall.json">overall.json</a>, <a href="/api/v1/overall.csv">overall.csv</a>.{arch}</p>
</section>
{chart_block}
<section class="wrap block">
  <h2>All models</h2>
  <div class="table-wrap"><table class="results overall"><caption class="sr-only">Index and per-benchmark scores per model</caption>
  <thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table></div>
  <p class="fine">Index cells: mean percentile, then the number of benchmark families behind it. Benchmark cells: the published score, linked to its source, then its percentile. Sorting a benchmark column sorts by percentile. Click a header to sort.</p>
</section>
<section class="wrap block">
  <h2>How it is computed</h2>
  <ul class="fine">{"".join(f"<li>{esc(doc['method'][k])}</li>" for k in ("percentile", "row_choice", "version_choice", "secfix", "price", "pareto"))}</ul>
  <h3>Read with care</h3>
  <ul class="fine">{caveats}</ul>
  <h3>Benchmark families</h3>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Benchmark families in the index</caption>
  <thead><tr><th scope="col">Family</th><th scope="col">Group</th><th scope="col">Versions used</th><th scope="col" class="num">Models</th></tr></thead><tbody>{"".join(fam_rows)}</tbody></table></div>
  {src_block}
  <h3>Not included</h3>
  <ul class="fine">{not_used}</ul>
</section>"""
    by_id = {m["id"]: m for m in doc["models"]}
    when = datetime.fromisoformat(doc["version"]).strftime("%b %Y") if doc["version"] else ""
    title = f"LLM index across benchmarks, with price: {len(scored)} models" + (f", {when}" if when else "")
    desc = f"A cross-benchmark percentile index for {len(doc['models'])} LLMs: security bug fixing, coding and reasoning leaderboards, OpenRouter prices and a Pareto frontier."
    if scored:
        top = max(scored, key=lambda m: m["indexes"]["overall"]["score"])
        front = [by_id[i]["model"] for i in doc["pareto"]["overall"] if i in by_id]
        desc = (
            f'{top["model"]} leads at {top["indexes"]["overall"]["score"]:.1f} of 100. {len(front)} models are on the price-performance frontier, '
            f'from {front[0]} up. Percentiles from security bug fixing, coding and reasoning leaderboards, OpenRouter prices'
            + (f', as of {doc["version"]}.' if doc["version"] else ".")
        )
    files = [(f"{API}/overall.json", "application/json"), (f"{API}/overall.csv", "text/csv")] + ([(archive, "application/json")] if archive else [])
    ds = dataset_ld(
        ctx, "Overall LLM index across benchmarks, with price",
        f'{doc["scope"]} {doc["method"]["percentile"]} Covers {len(doc["models"])} models, {len(scored)} with an index. {doc["license"]}',
        "/overall/", doc["version"], files,
        ["overall index (mean percentile)", "coding index", "general index", "blended price, USD per million tokens", "Pareto frontier"],
        ["LLM leaderboard", "LLM benchmark index", "price performance", "Pareto frontier", "coding benchmarks", "model comparison"],
        "Each benchmark score is converted to a percentile among the listed models within one published table; the index is the mean percentile over at least two benchmark families.",
    )
    write_page(ctx, "/overall/", title, desc, body, ctx["og_home"], crumbs=[("Overall", "/overall/")], jsonld=[ds])


def main():
    site = json.loads((DATA / "site.json").read_text())
    bench_files = sorted((DATA / "benchmarks").glob("*.json"))
    benches = [analyze(json.loads(p.read_text())) for p in bench_files]
    bench = benches[0]
    generated = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    base = site["url"].rstrip("/")

    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "api" / "v1" / "benchmarks").mkdir(parents=True)

    payloads = api_payloads(bench, site, generated)
    pairs = all_pairs(bench)
    cat = catalog(bench)
    bid = bench["id"]
    version = bench.get("version") or bench["date"]
    arch_name, arch_sha = freeze(payloads[f"benchmarks/{bid}.json"], bid, version)
    payloads["pairs.json"] = pairs_doc(bench, pairs, generated)
    extra = model_docs(bench, cat, pairs, payloads["models.json"]["models"], generated, base)
    idx = payloads["index.json"]
    idx["benchmarks"][0]["version"] = version
    idx["versions"] = [{
        "benchmark": bid, "version": version, "url": f"{base}/archive/{arch_name}", "sha256": arch_sha,
        "note": "Frozen at publication and never edited. The live files above may change; cite this one.",
    }]
    idx["endpoints"].update({
        "pairs": f"{base}{API}/pairs.json",
        "model": f"{base}{API}/models/{{id}}.json",
        "badge_json": f"{base}{API}/badges/{{id}}.json",
        "badge_svg": f"{base}/badges/{{id}}.svg",
        "changelog": f"{base}/changelog/",
        "feed": f"{base}/feed.xml",
    })
    payloads.update(extra)
    ov = overall_doc(bench, cat, site, generated)
    payloads["overall.json"] = ov
    ov_archive = None
    if ov["version"] and any(m["indexes"]["overall"]["score"] is not None for m in ov["models"]):
        ov_name, ov_sha = freeze(ov, "overall", ov["version"])
        ov_archive = f"/archive/{ov_name}"
        idx["versions"].append({
            "benchmark": "overall", "version": ov["version"], "url": f"{base}{ov_archive}", "sha256": ov_sha,
            "note": "Cross-benchmark index as published on this date. Never edited.",
        })
    idx["endpoints"].update({"overall": f"{base}{API}/overall.json", "overall_csv": f"{base}{API}/overall.csv", "overall_page": f"{base}/overall/"})
    if ov["version"]:
        payloads["presets/roles.json"] = roles_doc(ov, base, generated)
        idx["endpoints"].update({"roles": f"{base}{API}/presets/roles.json", "cli": f"{base}/cli/llm-benches.mjs"})
    for rel, doc in payloads.items():
        dest = OUT / "api" / "v1" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(doc, indent=2, ensure_ascii=True) + "\n")
    (OUT / "badges").mkdir()
    for mid, e in cat.items():
        msg, color = badge_text(*e["primary"])
        (OUT / "badges" / f"{mid}.svg").write_text(badge_svg(bid, msg, color))
    (OUT / "api" / "v1" / "models.csv").write_text(models_csv(payloads["models.json"]["models"]))
    (OUT / "api" / "v1" / "overall.csv").write_text(overall_csv(ov))
    pre = payloads["recommend.json"]["presets"]
    (OUT / "api" / "v1" / "presets").mkdir(exist_ok=True)
    (OUT / "cli").mkdir()
    shutil.copyfile(ROOT / "cli" / "llm-benches.mjs", OUT / "cli" / "llm-benches.mjs")
    (OUT / "api" / "v1" / "presets" / "omp-model-roles.yml").write_text(
        f"# {base}{API}/recommend.json, generated {generated}\n# {SCOPE}\n" + pre["omp"]["yaml"]
    )
    oc = {"$schema": "https://opencode.ai/config.json", **pre["opencode"]}
    (OUT / "api" / "v1" / "presets" / "opencode.json").write_text(json.dumps(oc, indent=2) + "\n")

    tabs, panels = render_arms(bench)
    omp_yaml, opencode_json = render_presets(payloads["recommend.json"])
    models_total = len({m["name"] for a in bench["arms"] for m in a["models"]})
    calls_total = sum(a["model_calls"] for a in bench["arms"])

    css, js = asset("style.css"), asset("app.js")
    asset("posthog-1.457.11.js")  # posthog-js slim build (MIT), imported by app.js on the production host
    host = base.split("://", 1)[-1]
    og_home = render_og(og_svg(
        f'{bid.upper()} / {bench["date"]}', ["Which LLMs fix security bugs", "without false alarms"],
        "No LLM judge: a local check accepts or rejects every fix",
        [("Models", str(models_total)), ("Graded calls", f"{calls_total:,}"), ("Cases", str(bench["corpus"]["cases"])), ("Billed", fmt_usd(bench["spend_usd"]))],
        host,
    ), "og/home.png")
    ctx = {
        "bench": bench, "pairs": pairs, "catalog": cat, "base": base, "host": host, "sitemap": [], "og_home": og_home,
        "site": site, "indexable": indexable_pairs(bench),
        "page_tpl": Template((SRC / "page.html").read_text()),
        "common": {
            "title": esc(site["title"]), "url": esc(base), "css": css, "js": js, "year": datetime.now(timezone.utc).year,
            "author": esc(site["author"]), "author_url": esc(site["author_url"]), "generated": esc(generated),
            "source": esc(site["source"]),
        },
    }
    for e in cat.values():
        model_page(ctx, e)
    for key, entries in sorted(pairs.items()):
        vs_page(ctx, key, entries)
    models_index(ctx)
    overall_page(ctx, ov, ov_archive)
    compare_index(ctx)
    changes = load_changelog()
    changelog_page(ctx, changes)
    not_found_page(ctx)
    (OUT / "feed.xml").write_text(rss(ctx, changes, site))
    (OUT / "sitemap.xml").write_text(sitemap(ctx, generated[:10]))

    arm0 = bench["arms"][0]
    lead = arm0["roles"].get("quality")
    home_title = f"LLM security bug-fix benchmark: {models_total} models, F1 and cost per fix"
    home_desc = f"{models_total} LLMs fixing security bugs, graded by a local check instead of an LLM judge."
    if lead:
        home_desc += (
            f' {lead["name"]} leads the {arm0["id"]} run: F1 {fmt_f(f1(lead))}, '
            f'{fmt_usd(lead["derived"]["cost_per_accepted_fix_usd"])} per accepted fix.'
        )
    home_desc += f' Data as of {bench["date"]}.'
    home_ds = dataset_ld(
        ctx, f'{bench["title"]} ({bid})',
        f'{bench["summary"]} {models_total} models across {len(bench["arms"])} runs, {calls_total:,} graded calls. '
        "Every fix is accepted or rejected by a deterministic local check, not an LLM judge; costs are provider-billed.",
        "/", version,
        [(f"{API}/benchmarks/{bid}.json", "application/json"), (f"{API}/models.csv", "text/csv"), (f"/archive/{arch_name}", "application/json")],
        ["F1", "confirmed fixes", "false alarms on patched controls", "provider-billed cost per accepted fix", "latency", "detector rule generalization"],
        ["LLM benchmark", "security bug fixing", "vulnerability repair", "AI code review", "cost per accepted fix", "false positives"],
        "Each model gets a file and a local check for one bug class; a deterministic check accepts or rejects the fix, and already-fixed control files measure false alarms.",
    )
    tpl = Template((SRC / "index.html").read_text())
    page = tpl.substitute(
        title=esc(site["title"]),
        description=esc(home_desc),
        home_title=esc(home_title),
        head_extra=head_extra(None, [home_ds]),
        url=esc(base),
        author=esc(site["author"]),
        author_url=esc(site["author_url"]),
        source=esc(site["source"]),
        css=css,
        js=js,
        og_tags=og_meta(base, og_home),
        picker=render_picker(bench),
        stat_pairs=sum(len(v) for v in pairs.values()),
        archive_url=esc(f"/archive/{arch_name}"),
        archive_name=esc(arch_name),
        bench_title=esc(bench["title"]),
        bench_date=esc(bench["date"]),
        bench_summary=esc(bench["summary"]),
        stat_models=models_total,
        stat_calls=f"{calls_total:,}",
        stat_spend=esc(fmt_usd(bench["spend_usd"])),
        stat_cases=bench["corpus"]["cases"],
        stat_classes=bench["corpus"]["classes"],
        findings=render_findings(bench),
        edge=render_edge(bench),
        compare=render_compare(),
        compare_checked=esc(COMPARE_CHECKED),
        tabs=tabs,
        panels=panels,
        comparability=esc(bench["comparability"]),
        scope=esc(SCOPE),
        omp_yaml=omp_yaml,
        opencode_json=opencode_json,
        api_base=esc(base + API),
        bench_id=esc(bench["id"]),
        harness=esc(", ".join(bench["harness"])),
        donate=render_donate(site),
        generated=esc(generated),
        year=datetime.now(timezone.utc).year,
    )
    (OUT / "index.html").write_text(page)
    for name in ("_headers", "robots.txt", "llms.txt"):
        src = SRC / name
        if src.exists():
            text = src.read_text().replace("$url", base)
            (OUT / name).write_text(text)
    print(f"built {OUT} ({len(payloads)} api files, {len(ctx['sitemap'])} pages, og={'yes' if og_home else 'no'}, segno={'yes' if segno else 'no'})")


if __name__ == "__main__":
    main()
