#!/usr/bin/env python3
import bisect
import hashlib
import html
import json
import csv
import io
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import urllib.parse
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from email.utils import format_datetime
from pathlib import Path
from string import Template

import picks
from page_markdown import md_path, page_markdown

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
    "These picks come from this benchmark only: security bug fixing and detector writing, with thinking off, "
    "routed through OpenRouter. They do not rank models for general coding work."
)


def is_bbeh(bench):
    return bench.get("kind") == "bbeh"


def bench_model_names(bench):
    if is_bbeh(bench):
        return {a["name"] for a in bench["arms"]}
    return {m["name"] for a in bench["arms"] for m in a["models"]}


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
    if is_bbeh(bench):
        return bench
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
    if is_bbeh(bench):
        return bbeh_api_payloads(bench, site, generated)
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
    return [f'<svg class="{cls}" viewBox="0 0 {W} {H}" role="group" aria-labelledby="{cid}-t">', f'<title id="{cid}-t">{esc(title)}</title>']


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
        out.append(f'<circle class="hit" cx="{X(per_1k(m)):.1f}" cy="{Y(f1(m)):.1f}" r="13" tabindex="0" role="img" aria-label="{esc(label)}" {tip_attr(title, model_tip(m))}/>')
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
        out.append(f'<circle class="hit" cx="{X(fa(m)):.1f}" cy="{Y(rc(m)):.1f}" r="13" tabindex="0" role="img" aria-label="{esc(label)}" {tip_attr(m["name"], rows)}/>')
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
    return f'<rect class="hit hit-row" x="0" y="{y}" width="{ROW_W}" height="{ROW_H}" tabindex="0" role="img" aria-label="{esc(label)}" {tip_attr(title, rows)}/>'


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
        f'With verdict-only scoring, where a claim of the right bug class counts as correct even if the fix does not pass the local check, {esc(top_v["name"])} has the highest verdict-only F1. {esc(lead["name"])} ranks {by_verdict[lead["id"]]} of {n} by verdict-only F1. '
        f'With the fix check, {esc(lead["name"])} has the highest F1 at {fmt_f(f1(lead))}. {esc(top_v["name"])} has F1 {fmt_f(f1(top_v))} with the fix check. '
        f'{esc(gap["name"])} names the right bug in {gv * 100:.0f}% of vulnerable files. The local check accepts fixes from {esc(gap["name"])} in {(gap["recon"]["recall"] or 0) * 100:.0f}% of vulnerable files.'
    )
    card1 = edge_card(
        "edge-claims", "Verdict-only F1 and F1 with the fix check", lede1,
        render_dumbbell("ce-claims", "Verdict-only F1 against F1 with the fix check, main run", rows, "F1", ["Verdict", "Fix"]),
        legend_key("a", "Verdict only: says vulnerable, right bug class") + legend_key("b", "Fix accepted by the check"),
        "Verdict-only scoring counts a claim of the right bug class on a vulnerable file as correct. Detection-only benchmarks use this scoring rule. The columns headed Verdict and Fix show the verdict-only rank and the F1-with-fix-check rank.",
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
                f'The same {len(pairs)} models ran without the local check. The best result without the check fixes {best_b["recon"]["confirmed"]} of {best_b["recon"]["positives"]} bugs. '
                f'{zero} of {len(pairs)} models fix no bug without the check. Every model raises false alarms on {min(fas) * 100:.0f} to {max(fas) * 100:.0f}% of the already-fixed controls.'
            )
            cards.append(edge_card(
                "edge-blind", "Fixes without the local check", lede2,
                render_dumbbell("ce-blind", "Recall with and without the local check", rows, "Bugs fixed (%)"),
                legend_key("a", "Blind, no check") + legend_key("b", "With the local check"),
                "The run without the local check used 10 bug cases per model instead of 40. It also used a later harness revision. The exact gap therefore mixes the effect of the check with the case count and the harness revision.",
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
            lede3 = f'{esc(lead["name"])} has the highest F1 in the main run. {esc(lead["name"])} also has the lowest cost per accepted fix: ${lc:.3f}.'
        else:
            lede3 = (
                f'{esc(cheap["name"])} has the lowest cost per accepted fix: ${cc:.3f}. {esc(lead["name"])} has the highest F1 in the main run and costs ${lc:.3f} per accepted fix, {lc / cc:.0f}x more than {esc(cheap["name"])}. '
                f'{esc(lead["name"])} fixes {lead["recon"]["confirmed"]} bugs and raises {lead["recon"]["false_positive"]} false alarms. {esc(cheap["name"])} fixes {cheap["recon"]["confirmed"]} bugs and raises {cheap["recon"]["false_positive"]} false alarms.'
            )
        cards.append(edge_card(
            "edge-cost", "Cost per accepted fix", lede3,
            render_logdots("ce-cost", "Provider-billed cost per accepted fix, main run", rows, "USD per accepted fix, log scale"),
            note="The cost per accepted fix is the provider-billed cost of the whole run divided by the number of fixes the local check accepted. The whole-run cost includes detector-writing tasks. These are billed costs. They are not list prices.",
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
            f'Every bug class ran twice with a different seed. {esc(best_s["name"])} has the same graded result on {best_s["stability"]["same_outcome"]} of {best_s["stability"]["pairs"]} seed pairs. '
            f'{esc(worst_s["name"])} has the same graded result on {worst_s["stability"]["same_outcome"]} of {worst_s["stability"]["pairs"]} seed pairs. {esc(flip["name"])} has a fix accepted on one seed and rejected on the other for {flip["stability"]["fix_flips"]} of {flip["stability"]["positive_pairs"]} bug classes.'
        )
        cards.append(edge_card(
            "edge-seeds", "Same graded result on both seeds", lede4,
            render_hbars("ce-seeds", "Same result on both seeds, main run", rows, 1.0, [0, 0.25, 0.5, 0.75, 1.0], lambda t: f"{t * 100:.0f}%", "Seed pairs with the same result"),
            note="The graded result of one case is one of: fix accepted, fix rejected, bug missed, false alarm, correct silence (no bug claimed on a fixed control), or no answer.",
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
                    ["Rules that generalize", f'{i["generalized"]}/{i["classes"]}'],
                    ["Rules silent on clean files", f'{i["clean_rules"]}/{i["classes"]}'],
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
                f'A detector rule counts as generalized only when it fires on held-out vulnerable files and does not fire on clean files. {esc(best_d["name"])} has {best_d["instrument"]["generalized"]} of {k} detector rules that generalize. '
                f'The keyword matcher has an average example score of {kw["instrument_avg_score"]:.2f}. The keyword matcher has 0 of {kw["instrument_rules"]} rules that generalize. '
                f'The keyword matcher fires {kw["negative_hits"]} times on clean files.'
            )
        cards.append(edge_card(
            "edge-detect", "Detector rules on held-out files", lede5,
            render_hbars("ce-detect", "Detector rules that generalize to held-out files, main run", rows, k, list(range(0, k + 1)), str, "Rules that generalize"),
            note="The keyword matcher is a control baseline. It ran on the same detector tasks in the premium run and in the new-models run (arm id `supplemental`).",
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
        ("Median", "num", "Median wall time per call, seconds"),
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
        '<p class="fine">The keyword matcher writes rules that match the examples and fail every held-out check. The benchmark therefore scores held-out generalization.</p></details>'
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
            skipped_note = f'<p class="fine">Incomplete models are not plotted: {esc(names)}.</p>'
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
      <span class="legend"><svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-front"/></svg>Frontier <svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Not on the frontier <svg class="key" width="14" height="14" aria-hidden="true"><line x1="1" y1="7" x2="13" y2="7" class="key-ci"/><line x1="7" y1="1" x2="7" y2="13" class="key-ci"/></svg>95% intervals</span>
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


def asset(name, fill=None):
    data = (SRC / name).read_bytes()
    for key, value in (fill or {}).items():
        data = data.replace(key.encode(), value.encode())
    h = hashlib.sha256(data).hexdigest()[:10]
    dest = OUT / "assets" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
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
        ("Latency, median / 95th percentile", f"{p50:.0f}s" + small(f"{p95:.0f}s")),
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
            f'{r["false_positive"]}/{r["negatives"]} false alarms, {fmt_usd(cost(m0))} billed.'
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
  <p class="eyebrow">{esc(vlabel(e["vendor"]))}{", <code>" + esc(e["openrouter"]) + "</code>" if e["openrouter"] else ""}</p>
  <h1>{esc(e["name"])}</h1>
  <p class="lead">{esc(lead)}</p>
  <p class="fine">Each run uses a different harness revision and task set. Compare models within one run. Data as of {esc(bench["date"])}.</p>
</section>
{"".join(sections)}
{badge}
<section class="wrap block" id="data" aria-labelledby="h-data">
  <h2 id="h-data">Data</h2>
  <p>Every number on this page: <a href="{API}/models/{e["id"]}.json"><code>GET {API}/models/{e["id"]}.json</code></a>. All models: <a href="{API}/models.json">models.json</a>, <a href="{API}/models.csv">models.csv</a>.</p>
</section>"""
    og = og_card(
        f'og/models/{e["id"]}.png', f'{bench["id"]}, {arm0["id"]} run', [e["name"]],
        f'{vlabel(e["vendor"])}: security bug fixing, partial run',
        [("Tasks done", f'{m0["tasks"]} of {m0["planned_tasks"]}'), ("Rank", "none, partial run")], f'{ctx["host"]}{model_url(e["id"])}',
    ) if not m0["complete"] else None
    if m0["complete"]:
        rank, n = run_rank(arm0, m0)
        r = m0["recon"]
        og = og_card(
            f'og/models/{e["id"]}.png',
            f'{bench["id"]}, {arm0["id"]} run', [e["name"]], f'{vlabel(e["vendor"])}: security bug fixing, graded by a local check',
            [("F1", fmt_f(r["f1"])), ("Rank", f"#{rank} of {n}"), ("False alarms", f'{r["false_positive"]}/{r["negatives"]}'), ("Run cost", fmt_usd(cost(m0)))],
            f'{ctx["host"]}{model_url(e["id"])}',
        )
    if m0["complete"]:
        rank, n = run_rank(arm0, m0)
        title = f'{e["name"]} security bug-fix results: F1 {fmt_f(m0["recon"]["f1"])}, #{rank} of {n}'
    else:
        title = f'{e["name"]}: security bug-fix benchmark results'
    crumbs = [("Models", "/models/"), (e["name"], model_url(e["id"]))]
    write_page(ctx, model_url(e["id"]), title, desc, body, og, crumbs=crumbs, robots=None if m0["complete"] else "noindex,follow", lastmod=bench_day(bench))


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
    out.append(f'<rect class="hit" x="{X(lo) - 8:.1f}" y="{y - 12}" width="{X(hi) - X(lo) + 16:.1f}" height="24" tabindex="0" role="img" aria-label="{esc(f"Difference {d:+.3f}, 95% interval {lo:+.3f} to {hi:+.3f}")}" {tip_attr("F1 difference", rows)}/>')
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
  <p class="fine">Bold marks the better value in each row. Only the F1 difference has a significance test. With these case counts, most other differences are within noise.</p>
</section>""")
    title = f'{A["name"]} vs {B["name"]}: security bug fixing head to head'
    desc = vs_sentence(first)
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/compare/">Compare</a></p>
  <h1><a class="h-link" href="{model_url(A["id"])}">{esc(A["name"])}</a> <span class="vs">vs</span> <a class="h-link" href="{model_url(B["id"])}">{esc(B["name"])}</a></h1>
  <p class="lead">{esc(desc)}</p>
</section>
{"".join(sections)}
<section class="wrap block" id="other" aria-labelledby="other-h">
  <h2 id="other-h">Other kinds of work</h2>
  {compare_table(ctx["picks"], *key)}
  <p class="fine">A tie means the data does not show a difference. <a href="/compare/?a={esc(key[0])}&amp;b={esc(key[1])}">Change the models</a></p>
</section>
<section class="wrap block">
  <p class="fine">More: <a href="{model_url(A["id"])}">all results for {esc(A["name"])}</a>, <a href="{model_url(B["id"])}">all results for {esc(B["name"])}</a>, <a href="/compare/#security">every tested pair</a>. Method: the difference is a bootstrap over resampled cases, 4,000 draws per model, the same test that marks ties with #1 on the main page.</p>
</section>"""
    a, b, t = first["a"], first["b"], first["test"]
    if t["verdict"] == "tie":
        sub = "Within noise on F1"
    elif t["verdict"]:
        sub = f'{(a if t["verdict"] == "a" else b)["name"]} ahead on F1'
    else:
        sub = "F1 not tested"
    og = og_card(
            f'og/compare/{key[0]}-vs-{key[1]}.png',
            f'Head to head, {first["arm"]["id"]} run', [a["name"], f'vs {b["name"]}'], sub,
        [("F1", f"{f1(a):.2f} / {f1(b):.2f}"), ("Fixed", f'{a["recon"]["confirmed"]} / {b["recon"]["confirmed"]}'),
         ("False alarms", f'{a["recon"]["false_positive"]} / {b["recon"]["false_positive"]}'), ("Per 1k tasks", f"{fmt_k(per_1k(a))} / {fmt_k(per_1k(b))}")],
        f'{ctx["host"]}{vs_url(a["id"], b["id"])}',
        )
    crumbs = [("Compare", "/compare/"), (f'{A["name"]} vs {B["name"]}', vs_url(*key))]
    robots = None if key in ctx["indexable"] else "noindex,follow"
    write_page(ctx, vs_url(*key), title, desc, body, og, crumbs=crumbs, robots=robots, lastmod=bench_day(ctx["bench"]))


POPULAR_PAIRS = [
    ("claude-opus-5.6", "gpt-6.3-astra"), ("claude-opus-5.6", "claude-sonnet-5.6"), ("claude-opus-5.6", "claude-fable-5.2"), ("claude-opus-5.5", "claude-opus-5.6"),
    ("gpt-6.3-astra", "gemini-4-neon"), ("gpt-6.2-sol", "gpt-6.3-astra"), ("deepseek-v4.1-flash-1214", "glm-5.3-flash"), ("claude-opus-5.6", "kimi-k3.1-pro"), ("claude-haiku-5.5", "gpt-6-luna"),
]


def by_vendor(doc, mid):
    return next(r["vendor"] for t in doc["tasks"] for r in t["rows"] if r["id"] == mid)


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
    bench, pairs, doc = ctx["bench"], ctx["pairs"], ctx["picks"]
    blocks = []
    for arm in bench["arms"]:
        mx = matrix(arm, pairs)
        if mx:
            blocks.append(f'<h3 id="run-{arm["id"]}">{esc(arm["label"])} <span class="of">{esc(arm["id"])} run</span></h3>{mx}')
    n = sum(len(v) for v in pairs.values())
    names = dict(pick_models(doc))
    leaders = [i for i in doc["tasks"][0]["tied"]]
    a, b = leaders[0], next((i for i in leaders if by_vendor(doc, i) != by_vendor(doc, leaders[0])), leaders[-1])

    def options(chosen):
        return "".join(f'<option value="{esc(i)}"{" selected" if i == chosen else ""}>{esc(name)}</option>' for i, name in names.items())

    popular = []
    for x, y in POPULAR_PAIRS:
        if x in names and y in names and any({x, y} <= {r["id"] for r in t["rows"]} for t in doc["tasks"]):
            popular.append(f'<li><a href="/compare/?a={esc(x)}&amp;b={esc(y)}">{esc(names[x])} vs {esc(names[y])}</a></li>')
    popular_html = f'<h2>Often compared</h2><ul class="pick-jump">{"".join(popular)}</ul>' if popular else ""
    body = f"""
<section class="hero wrap page-hero">
  <h1>Compare two LLMs side by side</h1>
  <p class="lead">Choose two of {len(names)} models. You see their scores and costs for each kind of work, and whether the difference is real or within the error margin.</p>
  <form class="cmp-form" id="compare" method="get" action="/compare/">
    <label>First model <select name="a">{options(a)}</select></label>
    <label>Second model <select name="b">{options(b)}</select></label>
    <noscript><p>The choice needs JavaScript. All data is in <a href="{API}/picks.json">picks.json</a>.</p></noscript>
  </form>
  <div id="compare-out" aria-live="polite">{compare_table(doc, a, b)}</div>
  <p class="fine">A tie means the data does not show a difference. It does not prove that the models are equal. Scores belong to a model with its agent program and reasoning level, so they may differ in your setup. <a href="/pick/">How each kind of work is tested</a></p>
  {popular_html}
</section>
<section class="wrap block" id="security" aria-labelledby="security-h">
  <h2 id="security-h">All {n} tests on security bugs</h2>
  <p>Every pair of models in the same run of our security fix benchmark has a bootstrap test of the F1 difference. A sign belongs to the model in the row. Click it to open the full comparison of that pair.</p>
  <ul class="mx-legend"><li><span class="mx-key v-ahead">+</span>Ahead at 95%</li><li><span class="mx-key v-behind">&minus;</span>Behind at 95%</li><li><span class="mx-key v-tie">=</span>Within noise</li></ul>
  {"".join(blocks)}
</section>
<script type="module" src="{ctx["compare_js"]}"></script>"""
    og = og_card(
        "og/compare.png", "Compare", ["Two models side by side,", "with ties marked"], "Scores, costs and the error margin for each kind of work",
        [("Models", str(len(names))), ("Kinds of work", str(len(doc["tasks"]))), ("Interval", "95%")], f'{ctx["host"]}/compare/',
    )
    desc = f"Choose two of {len(names)} LLMs and compare scores and real costs for coding, security, science and chat. Shows when a difference is only noise."
    write_page(ctx, "/compare/", "Compare LLMs side by side: scores, cost and real ties", desc, body, og, crumbs=[("Compare", "/compare/")], lastmod=doc["version"][:10])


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
  <h1>All {len(cat)} models</h1>
  <p class="lead">The table shows F1 and rank for each run the model took part in. Each run uses a different harness revision and task set. Read each column on its own. A value in one column does not describe performance in another column.</p>
</section>
<section class="wrap block">
  <div class="table-wrap"><table class="results models-index"><caption class="sr-only">Models and their F1 per run</caption>
  <thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>
  <p class="fine">Click a header to sort. Head-to-head tests within each run: <a href="/compare/#security">every pair</a>.</p>
</section>"""
    lead_arm = arms[0]
    podium = [m for m in lead_arm["models"] if m["complete"]][:3]
    og = og_card(
        "og/models.png", "Models", [f"{len(cat)} models tested", "on security bug fixing"], f'Top of the {lead_arm["id"]} run by F1',
        [(f"#{i + 1}", m["name"], f"F1 {fmt_f(f1(m))}") for i, m in enumerate(podium)], f'{ctx["host"]}/models/',
    )
    write_page(ctx, "/models/", f"{len(cat)} LLMs tested on fixing security bugs: F1 and rank", f"F1 and rank for {len(cat)} LLMs on the security bug-fix benchmark, run by run. Each model has a page with intervals, false alarms, billed cost and head-to-head tests.", body, og, crumbs=[("Models", "/models/")], lastmod=bench_day(bench))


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
    latest = entries[0]
    og = og_card(
        "og/changelog.png", "Changelog", ["What changed", "in the data and on the site"], clip_text(latest["title"], 80),
        [("Latest entry", latest["date"]), ("Entries", str(len(entries)))], f'{ctx["host"]}/changelog/',
    )
    write_page(ctx, "/changelog/", "Changelog: LLM Benches", clip_text(f"New benchmarks, runs, data refreshes and site changes, newest first. Latest: {latest['title']}, {latest['date']}."), body, og, crumbs=[("Changelog", "/changelog/")], lastmod=latest["date"])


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


def sitemap(ctx):
    pages = sorted(ctx["sitemap"], key=lambda p: p[0] != "/")
    urls = "".join(f"<url><loc>{esc(ctx['base'] + path)}</loc>{f'<lastmod>{lastmod}</lastmod>' if lastmod else ''}</url>\n" for path, lastmod in pages)
    return f'<?xml version="1.0" encoding="utf-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'


def bench_day(bench):
    return bench.get("version") or bench["date"]


def clip_name(name, limit=26):
    return name if len(name) <= limit else name[: limit - 3].rstrip() + "..."


def og_text(x, y, text, size, fill, wide=False, anchor="start"):
    fam = "Archivo Bench Wide, Archivo, Helvetica, sans-serif" if wide else "Archivo Bench, Archivo, Helvetica, sans-serif"
    return f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" fill="{fill}" text-anchor="{anchor}">{esc(text)}</text>'


def og_fit(text, size, width, wide=False):
    return min(size, int(width / max(1, len(text) * (0.68 if wide else 0.53))))


def og_svg(kicker, lines, sub, stats, foot):
    W, H = 1200, 630
    mat, grid, tape, ink, white, soft = "#0c4a3e", "#175a4c", "#ffc929", "#13201c", "#ffffff", "#c9ddd6"
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">', f'<rect width="{W}" height="{H}" fill="{mat}"/>']
    out += [f'<path d="M{x} 0V{H}" stroke="{grid}" stroke-width="1.5"/>' for x in range(60, W, 60)]
    out += [f'<path d="M0 {y}H{W}" stroke="{grid}" stroke-width="1.5"/>' for y in range(45, H, 60)]
    out += [
        f'<path d="M60 58V90M120 58V90M60 74H120" stroke="{white}" stroke-width="5" stroke-linecap="round"/><circle cx="90" cy="74" r="11" fill="{tape}"/>',
        og_text(140, 84, "llm-benches", 28, white, True),
        og_text(1140, 83, kicker, 24, soft, anchor="end"),
    ]
    size = min(80 if len(lines) == 1 else 62, min(og_fit(t, 80, 1080, True) for t in lines))
    y = 150 + size
    for i, t in enumerate(lines):
        if i:
            y += int(size * 1.14)
        out.append(og_text(60, y, t, size, white, True))
    if sub:
        out.append(og_text(60, y + 52, sub, og_fit(sub, 30, 1080), soft))
    if stats:
        notes = [st[2] if len(st) > 2 else "" for st in stats]
        top, h = 408, 162
        out.append(f'<rect x="60" y="{top}" width="1080" height="{h}" fill="{tape}"/>')
        out += [f'<path d="M{x} {top}v{16 if (x - 60) % 90 == 0 else 9}" stroke="{ink}" stroke-width="2"/>' for x in range(78, 1140, 18)]
        w = 1080 / len(stats)
        wide = max(len(st[1]) for st in stats) <= 17
        vs = min(og_fit(st[1], 44, w - 40, wide) for st in stats)
        for i, (st, note) in enumerate(zip(stats, notes)):
            x = 60 + i * w + 24
            out.append(og_text(f"{x:.1f}", top + 48, st[0], 23, ink))
            out.append(og_text(f"{x:.1f}", top + (96 if any(notes) else 112), st[1], vs, ink, wide))
            if note:
                out.append(og_text(f"{x:.1f}", top + 134, note, og_fit(note, 23, w - 40), ink))
    out.append(og_text(60, 607, foot, 23, soft))
    out.append("</svg>")
    return "\n".join(out)


def og_env():
    conf = OG_CACHE / "fonts.conf"
    conf.write_text(
        '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "fonts.dtd"><fontconfig>'
        f"<dir>{esc(SRC / 'fonts')}</dir><cachedir>{esc(OG_CACHE / 'fc')}</cachedir></fontconfig>"
    )
    return {**os.environ, "FONTCONFIG_FILE": str(conf), "PANGOCAIRO_BACKEND": "fc"}


def og_card(rel, kicker, lines, sub, stats, foot):
    """Draws a 1200x630 preview card. The URL carries the image hash, so link previews refetch it when it changes."""
    if not RSVG:
        return None
    svg = og_svg(kicker, lines, sub, stats, foot)
    key = hashlib.sha256(svg.encode()).hexdigest()[:20]
    OG_CACHE.mkdir(parents=True, exist_ok=True)
    cached = OG_CACHE / f"{key}.png"
    if not cached.exists():
        tmp = OG_CACHE / f"{key}.tmp"
        subprocess.run([RSVG, "-w", "1200", "-h", "630", "-o", str(tmp)], input=svg.encode(), check=True, env=og_env())
        tmp.replace(cached)
    dest = OUT / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(cached, dest)
    alt = f'{" ".join(lines)}. {sub}. ' + ", ".join(f"{st[0]}: {st[1]}" for st in stats)
    return {"url": f"/{rel}?v={hashlib.sha256(cached.read_bytes()).hexdigest()[:10]}", "alt": alt}


def og_meta(base, og):
    if not og:
        return '<meta name="twitter:card" content="summary">'
    url, alt = esc(base + og["url"]), esc(og["alt"])
    return (
        f'<meta property="og:image" content="{url}">\n<meta property="og:image:type" content="image/png">\n'
        f'<meta property="og:image:width" content="1200">\n<meta property="og:image:height" content="630">\n'
        f'<meta property="og:image:alt" content="{alt}">\n<meta name="twitter:card" content="summary_large_image">\n'
        f'<meta name="twitter:image" content="{url}">\n<meta name="twitter:image:alt" content="{alt}">'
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


BENCH_SHORT = {"secfix-v2": "Security fixes", "bbeh-search-effort": "Reasoning effort", "cheap-model-orchestration": "Orchestration"}


def nav_groups(ctx):
    own = [(f'/benchmarks/{b["id"]}/', BENCH_SHORT.get(b["id"], b["title"])) for b in ctx["benches"]]
    own += [(f'/studies/{s["id"]}/', BENCH_SHORT.get(s["id"], s["title"])) for s in ctx["studies"]]
    return [
        ("Choose a model", [("/", "By job"), ("/pick/", "Ties"), ("/compare/", "Compare two"), ("/overall/", "Rankings"), ("/cost-per-task/", "Cost per task"), ("/roles/", "Agent roles"), ("/decisions/", "Decision models"), ("/subscriptions/", "Subscriptions")]),
        ("Our benchmarks", [("/benchmarks/", "Overview"), *own, ("/models/", "Models")]),
        ("Data", [("/data/", "API and files"), ("/changelog/", "Changelog")]),
    ]


def nav_link(href, label, state):
    mark = f' aria-current="{state}"' if state else ""
    return f'<a href="{href}"{mark}>{esc(label)}</a>'


def nav_html(ctx, path):
    groups = nav_groups(ctx)

    def state(href):
        if path == href:
            return "page"
        return "true" if href not in ("/", "/benchmarks/") and path.startswith(href) else ""

    active = next((i for i, (_, pages) in enumerate(groups) if any(state(href) for href, _ in pages)), None)
    top = "".join(
        nav_link(pages[0][0], label, ("page" if path == pages[0][0] else "true") if i == active else "") for i, (label, pages) in enumerate(groups)
    )
    label, pages = groups[active or 0]
    sub = "".join(nav_link(href, name, state(href)) for href, name in pages)
    return top, f'<nav class="subnav" aria-label="{esc(label)}"><div class="wrap">{sub}</div></nav>'


def clip_text(text, limit=160):
    """Whole sentences up to the limit, or whole words when the first sentence is longer."""
    kept = ""
    for sentence in re.split(r"(?<=[.?!])\s+", text.strip()):
        if len(kept) + len(sentence) + 1 > limit:
            break
        kept = f"{kept} {sentence}".strip()
    return kept or text[: limit - 3].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def head_extra(robots, blocks):
    out = [f'<meta name="robots" content="{robots}">'] if robots else []
    return "\n".join(out + [ld_script(b) for b in blocks])


def write_page(ctx, path, title, description, body, og=None, crumbs=None, jsonld=(), robots=None, lastmod=None):
    if not isinstance(description, str):
        raise TypeError(f"{path}: the description must be a string")
    base = ctx["base"]
    rel = path.strip("/")
    standalone = rel.endswith(".html")
    blocks = list(jsonld)
    if crumbs:
        blocks.append(crumbs_ld(base, [("llm-benches", "/")] + crumbs))
    page = ctx["page_tpl"].substitute(
        page_title=esc(title),
        page_description=esc(clip_text(description)),
        canonical=esc(base + path),
        canonical_link="" if standalone else f'<link rel="canonical" href="{esc(base + path)}">',
        og_tags=og_meta(base, og),
        head_extra=head_extra(robots, blocks),
        md_link="" if standalone else f'<link rel="alternate" type="text/markdown" href="{esc(base + md_path(path))}" title="This page as Markdown">',
        nav=nav_html(ctx, path)[0],
        subnav=nav_html(ctx, path)[1],
        body=body,
        **ctx["common"],
    )
    dest = OUT / rel if standalone else OUT / rel / "index.html"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(page)
    if not standalone:
        md = OUT / md_path(path).lstrip("/")
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(page_markdown(title, description, base + path, lastmod, body, base))
    if not robots and not standalone:
        ctx["sitemap"].append((path, (lastmod or "")[:10]))


def not_found_page(ctx):
    body = """
<section class="hero wrap page-hero">
  <h1>Page not found</h1>
  <p class="lead">Nothing lives at this address. Benchmarks are listed on the <a href="/benchmarks/">benchmarks page</a>; model pages are under <a href="/models/">/models/</a>, pairwise comparisons under <a href="/compare/">/compare/</a>.</p>
  <p class="fine"><a href="/">Which model to use</a>, <a href="/benchmarks/">all benchmarks</a>, <a href="/overall/">rankings</a></p>
</section>"""
    write_page(ctx, "/404.html", "Page not found - LLM Benches", "This page does not exist on LLM Benches.", body, robots="noindex")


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


def render_picker(bench, models_url=None, pairs_url=None):
    models_url = models_url or f"{API}/models.json"
    pairs_url = pairs_url or f"{API}/pairs.json"
    opts = "".join(
        f'<option value="{esc(a["id"])}"{" selected" if i == 0 else ""}>{esc(a["label"])} ({esc(a["id"])})</option>'
        for i, a in enumerate(bench["arms"]) if any(m["complete"] for m in a["models"])
    )
    return f"""
<form class="picker-form" id="picker" data-models="{esc(models_url)}" data-pairs="{esc(pairs_url)}">
  <label><span>Run</span><select name="run">{opts}</select></label>
  <label><span>Budget per 1,000 tasks, USD</span><input name="budget" type="number" min="0" step="any" inputmode="decimal" placeholder="No limit"></label>
  <label><span>Max false alarms, %</span><input name="fa" type="number" min="0" max="100" step="1" value="25" inputmode="numeric"></label>
  <label class="check"><input type="checkbox" name="strict"><span>Use the upper end of the 95% interval for false alarms</span></label>
</form>
<div class="picker-out" id="picker-out" aria-live="polite"><p class="fine">Loading models.json&hellip;</p></div>
<noscript><p class="fine">The picker needs JavaScript. The same data is in <a href="{esc(models_url)}">models.json</a>.</p></noscript>"""


MIN_GROUP = 5
MIN_FAMILIES = 2
LABEL_REACH = 12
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
    "reason": "It is a composite of other benchmarks, so it is not part of this index. The roles page shows it next to cost per task, with attribution. The numbers stay under Artificial Analysis terms.",
}]
OVERALL_CAVEATS = [
    "A percentile is a rank among the models listed here. It is not a score on the benchmark itself. Adding or removing a model can change every percentile.",
    "Models have scores on different subsets of benchmark families. Check the family count before you compare two models.",
    "External scores come from their publishers. Publishers use different harnesses, agents and reasoning settings. Only the secfix family was run on this site.",
    "A dated snapshot (for example DeepSeek V4 Pro 0813) is listed as its own model with its own OpenRouter price. A leaderboard row with an undated model name counts for the model that the name refers to on OpenRouter.",
    "When a newer model of the same line scores at least as high as the older one in every benchmark they share, benchmarks that the newer model does not have yet are filled with the older model's result. Such values are estimates. They are marked with the older model's name in the table and as carried_from in the JSON.",
    "The index has no confidence interval. Treat differences of a few points as noise.",
    "Price is the OpenRouter list price per token. It is not the cost of a task. A model that uses more reasoning tokens costs more per task than the per-token price alone shows.",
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
            if r.get("cost_usd") and r.get("solved"):
                out[name]["usd_per_solved"] = round(r["cost_usd"] / r["solved"], 4)
    versions = [{"version": v or None, "models": len(by_version[v]), "used": v in groups} for v in ordered_versions(fam, by_version)]
    return out, versions


def usd_per_solved(fams):
    return (fams.get("terminal-bench") or {}).get("usd_per_solved")


def carry_over(own, reg):
    carried, replaced = {}, {}
    for new, o in reg.overrides.items():
        old = o.get("replaces")
        if new not in own or old not in own:
            continue
        a, b = own[new], own[old]
        shared = [f for f in a if f in b and a[f]["version"] == b[f]["version"]]
        if not shared or any(a[f]["value"] < b[f]["value"] for f in shared):
            continue
        carried[new] = {f: dict(b[f], carried_from=old) for f in b if f not in a}
        bills = usd_per_solved(a), usd_per_solved(b)
        prices = bills if None not in bills else tuple(blended(reg.resolve(n)["price"]) for n in (new, old))
        if None not in prices and prices[0] <= prices[1]:
            replaced[old] = new
    return carried, replaced


def blended(p):
    if not p or p.get("input_usd_per_m") is None or p.get("output_usd_per_m") is None:
        return None
    return round(p["input_usd_per_m"] + OUTPUT_WEIGHT * p["output_usd_per_m"], 4)


def index_front(models, key):
    pts = sorted(
        (m for m in models if not m["replaced_by"] and m["indexes"][key]["score"] is not None and (m["price"]["blended_usd"] or 0) > 0),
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
    own = {n: {fid: per_family[fid][n] for fid in per_family if n in per_family[fid]} for n in names}
    carried, replaced = carry_over(own, reg)
    unmatched = []
    models = []
    for name in names:
        info = reg.resolve(name)
        if info["matched"] is None:
            unmatched.append(name)
        mid = cat_ids.get(name) or slug(name)
        fams = {**own[name], **carried.get(name, {})}
        indexes = {}
        for key, _, grp in INDEXES:
            used = [fid for fid in fams if grp is None or group_of[fid] == grp]
            ok = len(used) >= MIN_FAMILIES
            indexes[key] = {
                "score": round(sum(fams[f]["percentile"] for f in used) / len(used), 1) if ok else None,
                "families": len(used),
                "carried": sum(1 for f in used if fams[f].get("carried_from")),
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
            "replaced_by": replaced.get(name),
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
            "row_choice": "A version is one published table: one benchmark release from one publisher. When a model has several rows in it (different agents or reasoning settings), the best score counts, as on the leaderboards themselves. Vendor-reported numbers are not used. Each vendor chooses its own harness and settings.",
            "version_choice": "Each model uses the first version in the family's preference order that has enough models: the official leaderboard first, then independent evaluators, newest release first. Versions are never mixed inside one percentile.",
            "secfix": f"Percentile of F1 among complete models in the model's first run with at least {MIN_GROUP} complete models. Runs used different harness revisions, so each run is its own group.",
            "indexes": {key: (f"Mean percentile over every family the model has, at least {MIN_FAMILIES}." if grp is None else f"Mean percentile over the {grp} families the model has, at least {MIN_FAMILIES}: " + ", ".join(f["id"] for f in families if f["group"] == grp) + ".") for key, _, grp in INDEXES},
            "price": f"blended_usd = input + {OUTPUT_WEIGHT} x output, OpenRouter list prices in USD per million tokens on {reg.openrouter.get('date')}.",
            "carried": "data/models.json names the model that a newer model of the same line replaces. If the newer model scores at least as high in every benchmark table they share, the benchmarks it lacks are filled with the older model's result and marked carried_from.",
            "replaced_by": "Set when, in addition, the newer model does not cost more: by the actual bill per solved Terminal-Bench 4.1 task when both have one, by list price otherwise. Replaced models stay in the table and leave the charts, the frontier and the presets.",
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
OVERALL_CSV_TAIL = ["replaced_by", "carried_families"]


def overall_csv(doc):
    fids = [f["id"] for f in doc["families"]]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(OVERALL_CSV_HEAD + [x for fid in fids for x in (f"{fid}_value", f"{fid}_version", f"{fid}_percentile")] + OVERALL_CSV_TAIL)
    for m in doc["models"]:
        ix, pr = m["indexes"], m["price"]
        row = [m["model"], m["id"], m["vendor"], m["openrouter"], m["canonical"],
               ix["overall"]["score"], ix["overall"]["families"], ix["coding"]["score"], ix["coding"]["families"],
               ix["general"]["score"], ix["general"]["families"], pr["blended_usd"], pr["input_usd_per_m"], pr["output_usd_per_m"],
               m["pareto"]["overall"]]
        for fid in fids:
            s = m["scores"].get(fid) or {}
            row += [s.get("value"), s.get("version"), s.get("percentile")]
        row += [m["replaced_by"], " ".join(f for f, s in m["scores"].items() if s.get("carried_from"))]
        w.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


ROLES_SCHEMA = 1
ROLES_VALUE_MIN = 70
ROLES_CHEAP_MIN = 50
ROLES_CANDIDATES = 5
RANKINGS = [
    ("coding", "coding", None, "desc", "Highest coding index; ties go to the lower price."),
    ("reasoning", "overall", None, "desc", "Highest overall index; ties go to the lower price."),
    ("coding_value", "coding", ROLES_VALUE_MIN, "price", f"Coding index of at least {ROLES_VALUE_MIN}, lowest value price first."),
    ("reasoning_value", "overall", ROLES_VALUE_MIN, "price", f"Overall index of at least {ROLES_VALUE_MIN}, lowest value price first."),
    ("cheap", "coding", ROLES_CHEAP_MIN, "price", f"Coding index of at least {ROLES_CHEAP_MIN}, lowest value price first."),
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
        "usd_per_solved": usd_per_solved(m["scores"]), "value_price_usd": m["value_price"],
        "page": m["page"] or f"{base}/overall/",
    }


def value_prices(pool):
    ratio = {m["id"]: usd_per_solved(m["scores"]) / m["price"]["blended_usd"] for m in pool if usd_per_solved(m["scores"]) and m["price"]["blended_usd"]}
    mid = statistics.median(ratio.values()) if ratio else 1
    return {m["id"]: round(m["price"]["blended_usd"] * math.sqrt(ratio.get(m["id"], mid) / mid), 4) for m in pool}


def roles_doc(ov, base, generated):
    pool = [m for m in ov["models"] if m["openrouter"] and m["price"]["blended_usd"] is not None and not m["replaced_by"]]
    prices = value_prices(pool)
    pool = [dict(m, value_price=prices[m["id"]]) for m in pool]
    rankings = {}
    for rid, key, floor, order, rule in RANKINGS:
        rows = [m for m in pool if m["indexes"][key]["score"] is not None and (floor is None or m["indexes"][key]["score"] >= floor)]
        if order == "desc":
            rows.sort(key=lambda m: (-m["indexes"][key]["score"], m["price"]["blended_usd"]))
        else:
            rows.sort(key=lambda m: (m["value_price"], -m["indexes"][key]["score"]))
        rankings[rid] = {"index": key, "rule": rule, "candidates": [roles_candidate(m, base) for m in rows[:ROLES_CANDIDATES]]}
    return {
        "schema": ROLES_SCHEMA,
        "generated_at": generated,
        "data_version": ov["version"],
        "source": f"{base}{API}/overall.json",
        "scope": "Model roles for coding agents, picked from the cross-benchmark index (coding and overall percentiles) and OpenRouter list prices. Indexes are relative to the models listed on this site.",
        "refs": "ref is openrouter/<OpenRouter slug>, the form omp and opencode use for OpenRouter; canonical is the models.dev id when known.",
        "price": ov["method"]["price"],
        "value_price": "value_price_usd = list price x sqrt(b / median b), where b = actual bill per solved Terminal-Bench 4.1 task / list price. The list price and the actual bill count equally. Without a bill it equals the list price.",
        "roles": ROLE_LANES,
        "rankings": rankings,
        "profiles": {name: {"description": d, "roles": r} for name, (d, r) in PROFILES.items()},
        "client": f"{base}/cli/llm-benches.mjs",
    }


def fmt_price(x):
    if x is None:
        return "-"
    return f"${x:,.0f}" if x >= 100 else f"${x:,.1f}" if x >= 10 else f"${x:,.2f}" if x >= 0.1 or x == 0 else f"${x:.4f}"


def overall_tip(doc, m, key):
    ix = m["indexes"]
    rows = [[label, f'{ix[k]["score"]:.1f} ({ix[k]["families"]} benchmarks)' if ix[k]["score"] is not None else f'- ({ix[k]["families"]})'] for k, label, _ in INDEXES]
    rows.append(["Price, in + 3 x out", fmt_price(m["price"]["blended_usd"]) + " per M"])
    if usd_per_solved(m["scores"]):
        rows.append(["Bill per solved task", f'{fmt_cost(usd_per_solved(m["scores"]))} (Terminal-Bench 4.1)'])
    rows += [[f"Estimate: {f['short']}", f'from {m["scores"][f["id"]]["carried_from"]}'] for f in doc["families"] if (m["scores"].get(f["id"]) or {}).get("carried_from")]
    return rows


def render_overall_chart(doc, key, label):
    pts = [m for m in doc["models"] if not m["replaced_by"] and m["indexes"][key]["score"] is not None and (m["price"]["blended_usd"] or 0) > 0]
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
    reach = {m["id"]: max((f["indexes"][key]["score"] for f in line if f["price"]["blended_usd"] <= m["price"]["blended_usd"]), default=0) for m in pts}
    near = {m["id"] for m in pts if m["id"] not in front and m["indexes"][key]["score"] >= reach[m["id"]] - LABEL_REACH}
    out.extend(place_fit_labels(pts, set(front) | near, pos, (ml - 6, mt, W - 4, mt + ph), near, [[pos(m) for m in line]]))
    for m in pts:
        x, y = pos(m)
        s = m["indexes"][key]["score"]
        title = m["model"] + ("  -  Pareto" if m["id"] in front else "")
        aria = f'{m["model"]}: {label.lower()} index {s:.1f}, price {fmt_price(m["price"]["blended_usd"])}'
        out.append(f'<circle class="hit" cx="{x:.1f}" cy="{y:.1f}" r="13" tabindex="0" role="img" aria-label="{esc(aria)}" {tip_attr(title, overall_tip(doc, m, key))}/>')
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
  <p class="fine">Names are shown for the frontier and, where there is room, for models within {LABEL_REACH} points of it. Point at any other dot to see its name. Models that a newer release replaces are only in the table.</p>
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
        tag = '<span class="tag tag-front">Pareto</span>' if m["pareto"]["overall"] else f'<span class="tag">Replaced by {esc(m["replaced_by"])}</span>' if m["replaced_by"] else ""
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
            if s.get("carried_from"):
                cells.append(f'<td class="num" data-v="{s["percentile"]:.1f}" title="{esc(tip)}, result of {esc(s["carried_from"])}"><span class="of">~{val} p{s["percentile"]:.0f}</span></td>')
                continue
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
<section class="wrap block results" aria-labelledby="index-h">
  <h2 id="index-h">Index vs price</h2>
  <div class="tabs" role="tablist" aria-label="Indexes">{"".join(tabs)}</div>
  {"".join(panels)}
</section>"""
    arch = f' Cite the frozen copy: <a href="{esc(archive)}">{esc(archive.rsplit("/", 1)[-1])}</a>.' if archive else ""
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Rankings</p>
  <p class="eyebrow">{len(fams)} benchmark families{f", updated {esc(doc['version'])}" if doc["version"] else ""}</p>
  <h1>One index across benchmarks</h1>
  <p class="lead">The index combines our security bug-fix runs with public coding and reasoning leaderboards. Each published score becomes a percentile among the models listed here. A percentile of 80 means the model scored higher than about 80% of the models in that table. Benchmarks are grouped into families. A family is one benchmark in its different published versions. The index is the mean of the percentiles for the benchmark families the model has. {len(scored)} of {len(doc["models"])} models have scores in at least {MIN_FAMILIES} benchmark families.</p>
  <p class="fine">Data: <a href="/api/v1/overall.json">overall.json</a>, <a href="/api/v1/overall.csv">overall.csv</a>.{arch}</p>
</section>
{chart_block}
<section class="wrap block">
  <h2>All models</h2>
  <div class="table-wrap"><table class="results overall"><caption class="sr-only">Index and per-benchmark scores per model</caption>
  <thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table></div>
  <p class="fine">Index cells show the mean percentile and the number of benchmark families used in the mean. Benchmark cells show the published score, linked to its source, and the percentile of that score. A grey value with ~ is the result of the older model that this one replaces, used as an estimate. Sorting a benchmark column sorts by percentile. Short names in the benchmark columns: {", ".join(f"{esc(f['short'])} = {esc(f['name'])}" for f in fams)}. Click a header to sort.</p>
</section>
<section class="wrap block">
  <h2>How it is computed</h2>
  <ul class="fine">{"".join(f"<li>{esc(doc['method'][k])}</li>" for k in ("percentile", "row_choice", "version_choice", "carried", "replaced_by", "secfix", "price", "pareto"))}</ul>
  <h3>Limits of the index</h3>
  <ul class="fine">{caveats}</ul>
  <h3>Benchmark families</h3>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Benchmark families in the index</caption>
  <thead><tr><th scope="col">Family</th><th scope="col">Group</th><th scope="col">Versions used</th><th scope="col" class="num">Models</th></tr></thead><tbody>{"".join(fam_rows)}</tbody></table></div>
  {src_block}
  <h3>Not included</h3>
  <ul class="fine">{not_used}</ul>
</section>"""
    by_id = {m["id"]: m for m in doc["models"]}
    when = datetime.fromisoformat(doc["version"][:10]).strftime("%b %Y") if doc["version"] else ""
    title = f"LLM index across benchmarks, with price: {len(scored)} models" + (f", {when}" if when else "")
    desc = f"A cross-benchmark percentile index for {len(doc['models'])} LLMs: security bug fixing, coding and reasoning leaderboards, OpenRouter prices and a Pareto frontier."
    og = None
    if scored:
        top = max(scored, key=lambda m: m["indexes"]["overall"]["score"])
        front = [by_id[i]["model"] for i in doc["pareto"]["overall"] if i in by_id]
        desc = (
            f'{top["model"]} leads at {top["indexes"]["overall"]["score"]:.1f} of 100. {len(scored)} LLMs ranked across security, coding and reasoning '
            f'benchmarks, with prices and {len(front)} best-value models.'
        )
        ranked = sorted(scored, key=lambda m: -m["indexes"]["overall"]["score"])[:3]
        og = og_card(
            "og/overall.png", f'Rankings, {doc["version"]}', [f"{len(scored)} LLMs ranked", "across benchmarks"],
            "Mean percentile over security, coding and reasoning tables, with prices",
            [(f"#{i + 1}", m["model"], f'{m["indexes"]["overall"]["score"]:.1f} of 100') for i, m in enumerate(ranked)], f'{ctx["host"]}/overall/',
        )
    files = [(f"{API}/overall.json", "application/json"), (f"{API}/overall.csv", "text/csv")] + ([(archive, "application/json")] if archive else [])
    ds = dataset_ld(
        ctx, "Overall LLM index across benchmarks, with price",
        f'{doc["scope"]} {doc["method"]["percentile"]} Covers {len(doc["models"])} models, {len(scored)} with an index. {doc["license"]}',
        "/overall/", doc["version"][:10] if doc["version"] else None, files,
        ["overall index (mean percentile)", "coding index", "general index", "blended price, USD per million tokens", "Pareto frontier"],
        ["LLM leaderboard", "LLM benchmark index", "price performance", "Pareto frontier", "coding benchmarks", "model comparison"],
        "Each benchmark score is converted to a percentile among the listed models within one published table; the index is the mean percentile over at least two benchmark families.",
    )
    write_page(ctx, "/overall/", title, desc, body, og, crumbs=[("Rankings", "/overall/")], jsonld=[ds], lastmod=doc["version"])


def fmt_cost(x):
    if x is None:
        return "-"
    if x >= 100:
        return f"${x:,.0f}"
    if x >= 10:
        return f"${x:.1f}"
    if x >= 1:
        return f"${x:.2f}"
    if x >= 0.1:
        return f"${x:.3f}"
    if x >= 0.01:
        return f"${x:.4f}"
    return f"${x:.5f}"


COST_SOURCE_LABELS = {
    "aa": "AA measured",
    "aa_carried": "AA measured earlier",
    "tokens": "AA tokens x list price",
    "calibration": "calibrated tokens x list price",
    "default": "1M tokens x list price",
}


def fit_model_name(ctx, mid, name):
    slug = mid.split("/", 1)[-1] if mid else ""
    if slug in ctx["catalog"]:
        return f'<a class="mname" href="{model_url(slug)}">{esc(name)}</a>'
    return f'<span class="mname">{esc(name)}</span>'


def place_fit_labels(pts, label_ids, pos, bounds, muted=(), lines=(), reserved=(), muted_cls="pt-label pt-label-dom"):
    x_min, y_min, x_max, y_max = bounds
    dots = {m["id"]: pos(m) for m in pts}
    taken = list(reserved)
    on_line = [
        (ax + (bx - ax) * k / 60, ay + (by - ay) * k / 60)
        for line in lines
        for (ax, ay), (bx, by) in zip(line, line[1:])
        for k in range(61)
    ]

    def crosses(box):
        return any(box[0] < x < box[2] and box[1] < y < box[3] for x, y in on_line)

    def hits(box, own):
        for i, (cx, cy) in dots.items():
            if i != own and box[0] < cx + 6 and box[2] > cx - 6 and box[1] < cy + 6 and box[3] > cy - 6:
                return True
        return any(box[0] < o[2] and box[2] > o[0] and box[1] < o[3] and box[3] > o[1] for o in taken)

    def nearest(box):
        return min(dots, key=lambda i: math.hypot(max(box[0] - dots[i][0], 0, dots[i][0] - box[2]), max(box[1] - dots[i][1], 0, dots[i][1] - box[3])))

    out = []
    labelled = [m for m in pts if m["id"] in label_ids]
    for m in sorted(labelled, key=lambda m: (m["id"] in muted, dots[m["id"]][1])):
        cx, cy = dots[m["id"]]
        w = len(m["name"]) * (6.0 if m["id"] in muted else 7.0)
        h = 12
        spots = [
            (cx + dx, cy + dy, anchor)
            for up, down in ((-7, 15), (-21, 29), (-35, 43))
            for dx, anchor in ((9, "start"), (-9, "end"), (0, "middle"))
            for dy in ((up, down) if dx else (up - 4, down + 5))
        ]
        free = []
        for i, (tx, ty, anchor) in enumerate(spots[:12] if m["id"] in muted else spots):
            x0 = tx if anchor == "start" else tx - w if anchor == "end" else tx - w / 2
            box = (x0, ty - h + 2, x0 + w, ty + 3)
            if box[0] < x_min or box[2] > x_max or box[1] < y_min - 8 or box[3] > y_max or hits(box, m["id"]):
                continue
            stray = nearest(box) != m["id"]
            if m["id"] in muted and (stray or crosses(box)):
                continue
            free.append((i // 6 * 2 + 3 * crosses(box) + 4 * stray, tx, ty, anchor, box))
        if free:
            _, tx, ty, anchor, box = min(free, key=lambda f: f[0])
            taken.append(box)
            cls = muted_cls if m["id"] in muted else "pt-label"
            out.append(f'<text class="{cls}" x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}">{esc(m["name"])}</text>')
        elif m["id"] not in muted:
            far = sorted(
                ((cx + dx, cy + dy, anchor) for dy in (-52, 56, -68, 72, -84, 88, -100, 104) for dx, anchor in ((24, "start"), (-24, "end"), (60, "start"), (-60, "end"))),
                key=lambda s: math.hypot(s[0] - cx, s[1] - cy),
            )
            for tx, ty, anchor in far:
                x0 = tx if anchor == "start" else tx - w
                box = (x0, ty - h + 2, x0 + w, ty + 3)
                if box[0] < x_min or box[2] > x_max or box[1] < y_min - 8 or box[3] > y_max or hits(box, m["id"]) or crosses(box):
                    continue
                ex = box[0] if anchor == "start" else box[2]
                ey = box[3] + 1 if ty < cy else box[1] - 1
                d = math.hypot(ex - cx, ey - cy)
                sx, sy = cx + (ex - cx) * 7 / d, cy + (ey - cy) * 7 / d
                taken.append(box)
                out.append(f'<line class="pt-leader" x1="{sx:.1f}" y1="{sy:.1f}" x2="{ex:.1f}" y2="{ey:.1f}"/>')
                out.append(f'<text class="pt-label" x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}">{esc(m["name"])}</text>')
                break
    return out


def line_tag(line, text, below, cls):
    if len(line) < 2:
        return [], []
    (ax, ay), (bx, by) = max(zip(line, line[1:]), key=lambda s: math.dist(*s))
    w, cx, cy = len(text) * 6.4 + 14, (ax + bx) / 2, (ay + by) / 2 + (20 if below else -20)
    box = (cx - w / 2, cy - 9, cx + w / 2, cy + 9)
    return [
        f'<rect class="line-tag {cls}" x="{box[0]:.1f}" y="{box[1]:.1f}" width="{w:.1f}" height="18" rx="9"/>'
        f'<text class="line-tag-text" x="{cx:.1f}" y="{cy + 4:.1f}" text-anchor="middle">{esc(text)}</text>'
    ], [(box[0] - 6, box[1] - 2, box[2] + 6, box[3] + 2)]


def short_day(d):
    return datetime.fromisoformat(d[:10]).strftime("%-d %b")


def fit_previous(ctx, fit, role=None):
    prev = ctx.get("fit_previous")
    if not prev or not fit.get("aa_index_version") or prev.get("aa_index_version") == fit["aa_index_version"]:
        return None
    chart = prev["roles"].get(role) if role else prev["chart"]
    if not chart:
        return None
    by_id = {p["id"]: p for p in chart["points"]}
    front = [by_id[i] for i in chart["frontier"] if i in by_id and by_id[i].get("cost_per_task_usd")]
    if len(front) < 2:
        return None
    return {"version": prev["aa_index_version"], "date": prev["catalog_generated_at"][:10], "current": fit["aa_index_version"], "current_date": fit["catalog_generated_at"][:10], "points": front}


def fit_legend(prev):
    line = '<svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line"/><circle cx="11" cy="5" r="4" class="key-front"/></svg>'
    old = '<svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line-prev"/><circle cx="11" cy="5" r="3.5" class="key-prev"/></svg>'
    items = [f"{line}Frontier"]
    items.append('<svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Other models')
    items.append('<svg class="key" width="12" height="12" aria-hidden="true"><circle cx="6" cy="6" r="5" class="key-pick"/></svg>Role pick')
    now = " ".join(f'<span class="legend-item">{i}</span>' for i in items)
    if not prev:
        return f'<span class="legend">{now}</span>'
    return (
        f'<span class="legend legend-split"><span class="legend-group"><b>New: AA v{esc(prev["current"])}, {short_day(prev["current_date"])}</b> {now}</span>'
        f'<label class="legend-group legend-prev"><input type="checkbox" class="prev-toggle" checked><b>Old: AA v{esc(prev["version"])}, {short_day(prev["date"])}</b> <span class="legend-item">{old}Frontier</span></label></span>'
    )


def fit_previous_note(prev):
    if not prev:
        return ""
    return (f'<p class="fine">Two versions of the AA Intelligence Index are on the chart. Green solid line and filled points: v{esc(prev["current"])}, {esc(prev["current_date"])}. Orange dashed line and hollow points: v{esc(prev["version"])}, {esc(prev["date"])}, with the prices of that day. Untick "Old" to hide the old version. '
            f'AA changed the tests between the versions, so compare a model only with models on the line of the same version. AA has not published v{esc(prev["current"])} scores for some older models; they appear only on the orange line.</p>')


def render_fit_chart(cid, points, frontier_ids, pick_ids, title, role_name=None, prev=None):
    pts = [
        p for p in points
        if p.get("intelligence") is not None
        and p.get("cost_per_task_usd") is not None
        and p["cost_per_task_usd"] > 0
    ]
    if len(pts) < 2:
        return ""
    front = set(frontier_ids)
    picks = set(pick_ids)
    W, H = 820, 420
    ml, mr, mt, mb = 58, 30, 24, 56
    pw, ph = W - ml - mr, H - mt - mb
    old = [dict(p, id="prev:" + p["id"]) for p in prev["points"]] if prev else []
    xs = [p["cost_per_task_usd"] for p in pts + old]
    lo, hi = min(xs) / 4, max(xs) * 1.6
    ymax = min(100, max(40, math.ceil((max(p["intelligence"] for p in pts + old) + 4) / 10) * 10))

    def X(v):
        return ml + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * pw

    def Y(v):
        return mt + ph - min(v, ymax) / ymax * ph

    def pos(p):
        return X(p["cost_per_task_usd"]), Y(p["intelligence"])

    out = svg_open(cid, W, H, title, cls="chart-svg fit-chart")
    out.append(
        f'<defs><linearGradient id="{cid}-grad" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" class="fit-stop-a"/><stop offset="1" class="fit-stop-b"/>'
        "</linearGradient></defs>"
    )
    step = 10 if ymax <= 70 else 20
    for y in range(0, ymax + 1, step):
        yy = Y(y)
        out.append(f'<line class="{"axis" if y == 0 else "grid"}" x1="{ml}" x2="{W - mr}" y1="{yy:.1f}" y2="{yy:.1f}"/>')
        out.append(f'<text class="tick" x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end">{y}</text>')
    for t in nice_log_ticks(lo, hi):
        xx = X(t)
        out.append(f'<line class="grid" x1="{xx:.1f}" x2="{xx:.1f}" y1="{mt}" y2="{mt + ph}"/>')
        out.append(f'<text class="tick" x="{xx:.1f}" y="{mt + ph + 18}" text-anchor="middle">{esc(fmt_tick(t))}</text>')
    out.append(f'<text class="corner" x="{ml + 10}" y="{mt + 14}">Better: higher intelligence, lower cost</text>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 8}" text-anchor="middle">Cost per task, USD, log scale</text>')
    out.append(f'<text class="axis-label" x="15" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 15 {mt + ph / 2:.1f})">AA Intelligence Index</text>')

    front_pts = sorted((p for p in pts if p["id"] in front), key=lambda p: p["cost_per_task_usd"])
    if len(front_pts) > 1:
        poly = " ".join(f"{pos(p)[0]:.1f},{pos(p)[1]:.1f}" for p in front_pts)
        base = Y(0)
        area = (
            f"{pos(front_pts[0])[0]:.1f},{base:.1f} {poly} "
            f"{pos(front_pts[-1])[0]:.1f},{base:.1f}"
        )
        out.append(f'<polygon class="frontier-area" points="{area}" fill="url(#{cid}-grad)"/>')
        out.append(f'<polyline class="frontier" points="{poly}"/>')
    if old:
        old.sort(key=lambda p: p["cost_per_task_usd"])
        out.append('<g class="prev-layer">')
        out.append('<polyline class="frontier frontier-prev" points="' + " ".join(f"{pos(p)[0]:.1f},{pos(p)[1]:.1f}" for p in old) + '"/>')
        out.extend(f'<circle class="pt pt-prev" cx="{pos(p)[0]:.1f}" cy="{pos(p)[1]:.1f}" r="4"/>' for p in old)
        out.append("</g>")

    def order(p):
        if p["id"] in picks:
            return 2
        if p["id"] in front:
            return 1
        return 0

    for p in sorted(pts, key=order):
        x, y = pos(p)
        is_pick = p["id"] in picks
        is_front = p["id"] in front
        if is_pick:
            out.append(f'<circle class="pick-ring" cx="{x:.1f}" cy="{y:.1f}" r="10"/>')
        cls = "pt pt-front" if is_front else "pt pt-dom"
        if is_pick:
            cls += " pt-pick"
        r = 6.5 if is_pick else 5.5 if is_front else 4.5
        out.append(f'<circle class="{cls}" cx="{x:.1f}" cy="{y:.1f}" r="{r}"/>')

    label_ids = front | picks
    prev_ids = {p["id"] for p in old}
    front_line, old_line = [pos(p) for p in front_pts], [pos(p) for p in old]
    tag, box = line_tag(front_line, f'AA v{prev["current"]}', True, "line-tag-now") if old else ([], [])
    old_tag, old_box = line_tag(old_line, f'AA v{prev["version"]}', False, "line-tag-prev") if old else ([], [])
    labels = place_fit_labels(pts + old, label_ids | prev_ids, pos, (ml - 6, mt, W - 4, mt + ph), prev_ids, [front_line, old_line], box + old_box, "pt-label pt-label-prev")
    out.extend(tag + [x for x in labels if "pt-label-prev" not in x])
    out.append('<g class="prev-layer">' + "".join(old_tag + [x for x in labels if "pt-label-prev" in x]) + "</g>")

    for p in old:
        x, y = pos(p)
        rows = [["Intelligence", f'{p["intelligence"]:.1f} (AA index v{prev["version"]})'], ["Cost per task", f'{fmt_cost(p["cost_per_task_usd"])}  ({COST_SOURCE_LABELS.get(p.get("cost_source"), "-")})'], ["Snapshot", prev["date"]], ["Effort", p.get("effort") or "default"]]
        aria = f'{p["name"]}, AA index v{prev["version"]}: intelligence {p["intelligence"]:.1f}, cost {fmt_cost(p["cost_per_task_usd"])} per task'
        out.append(f'<circle class="hit prev-layer" cx="{x:.1f}" cy="{y:.1f}" r="9" tabindex="0" role="img" aria-label="{esc(aria)}" {tip_attr(p["name"] + "  ·  v" + prev["version"], rows)}/>')

    for p in pts:
        x, y = pos(p)
        is_pick = p["id"] in picks
        is_front = p["id"] in front
        title_text = p["name"] + ("  ·  Pareto" if is_front else "") + ("  ·  role pick" if is_pick else "")
        rows = [
            ["Intelligence", f'{p["intelligence"]:.1f}'],
            ["Cost per task", f'{fmt_cost(p["cost_per_task_usd"])}  ({COST_SOURCE_LABELS.get(p.get("cost_source"), p.get("cost_source") or "-")})'],
        ]
        if p.get("aa_as_of"):
            rows.append(["AA data from", p["aa_as_of"][:10]])
        if p.get("price_blended_usd") is not None:
            rows.append(["Blended price", f'{fmt_price(p["price_blended_usd"])} per M'])
        rows.append(["Effort", p.get("effort") or "default"])
        if p.get("score") is not None:
            rows.append(["Role score", f'{p["score"]:.1f}'])
        if p.get("roles_pick"):
            rows.append(["Picked for", ", ".join(p["roles_pick"])])
        if p.get("selector"):
            rows.append(["Selector", p["selector"]])
        aria = f'{p["name"]}: intelligence {p["intelligence"]:.1f}, cost {fmt_cost(p["cost_per_task_usd"])} per task'
        if is_pick:
            aria += f', {role_name} pick' if role_name else ", role pick"
        out.append(
            f'<circle class="hit" cx="{x:.1f}" cy="{y:.1f}" r="13" tabindex="0" '
            f'role="img" aria-label="{esc(aria)}" {tip_attr(title_text, rows)}/>'
        )
    out.append("</svg>")
    return "\n".join(out)


def fit_require_text(req):
    parts = []
    if req.get("min_context") is not None:
        parts.append(f'context ≥ {int(req["min_context"] / 1000)}k')
    if req.get("min_max_output") is not None:
        parts.append(f'max output ≥ {int(req["min_max_output"] / 1000)}k')
    if req.get("tools"):
        parts.append("tools")
    if req.get("reasoning"):
        parts.append("reasoning")
    if req.get("providers"):
        parts.append("via " + ", ".join(req["providers"]))
    if req.get("max_price_out") is not None:
        parts.append(f'output ≤ ${req["max_price_out"]:g}/M')
    if req.get("max_blended_price") is not None:
        parts.append(f'blended ≤ ${req["max_blended_price"]:g}/M')
    if req.get("min_uptime_1d") is not None:
        parts.append(f'uptime ≥ {req["min_uptime_1d"]:g}%')
    if req.get("modalities_in"):
        parts.append("modalities " + ", ".join(req["modalities_in"]))
    if req.get("released_after"):
        parts.append(f'released after {req["released_after"]}')
    return " · ".join(parts)


def fit_role_meta(role):
    bits = [f'omp: {role["mapping"]["omp"]}']
    if role["mapping"].get("opencode"):
        bits.append(f'opencode: {role["mapping"]["opencode"]}')
    bits.append("effort: " + (role["effort"] or "auto"))
    if role.get("select"):
        bits.append("select: " + role["select"])
    if role.get("axes"):
        bits.append("axes: " + ", ".join(f"{k} {v:g}" for k, v in role["axes"].items()))
    req = fit_require_text(role.get("require") or {})
    if req:
        bits.append(req)
    return "".join(f"<li>{esc(b)}</li>" for b in bits)


def render_fit_role_panel(ctx, fit, role):
    name = role["name"]
    pick = role.get("pick")
    points = role["chart"]["points"]
    frontier = role["chart"]["frontier"]
    pick_ids = [pick["id"]] if pick else []
    prev = fit_previous(ctx, fit, name)
    chart = render_fit_chart(
        f"fit-{name}", points, frontier, pick_ids,
        f'AA Intelligence Index against cost per task, {name} role', role_name=name, prev=prev,
    )
    blurb = (
        f'{role["description"]}. The chart plots eligible models that have an AA Intelligence Index. The line connects the models on the '
        "intelligence-cost frontier. The ring marks the role pick."
    )
    pick_html = ""
    if pick:
        note = ""
        if not pick.get("on_pareto"):
            note = (
                '<p class="fine">This pick is not in the role Pareto set for cost per task. '
                "The modelfit value rule compares blended price per million tokens. It does not compare AA cost per task.</p>"
            )
        intel = f'{pick["intelligence"]:.1f}' if pick.get("intelligence") is not None else "-"
        endpoint_bit = (
            f'<span>endpoint <b>{esc(pick.get("endpoint_provider"))}</b></span>'
            if pick.get("endpoint_provider") else ""
        )
        pick_html = f"""
<div class="pick-card fit-pick-card">
  <p class="pick-role">role pick · {esc(name)}</p>
  <h3>{fit_model_name(ctx, pick["id"], pick["name"])}</h3>
  <p><code>{esc(pick["selector"])}</code></p>
  <div class="pick-stats">
    <span>score <b>{pick["score"]:.1f}</b></span>
    <span>cost/task <b>{esc(fmt_cost(pick["task_cost_usd"]))}</b></span>
    <span>intelligence <b>{esc(intel)}</b></span>
    <span>effort <b>{esc(pick.get("effort") or "default")}</b></span>
    <span>blended <b>{esc(fmt_price(pick["price_blended_usd"]))}/M</b></span>
    {endpoint_bit}
  </div>
  {note}
</div>"""
    else:
        pick_html = '<div class="pick-card fit-pick-card"><p class="pick-role">role pick</p><h3>No eligible model</h3></div>'

    by_id = {c["id"]: c for c in role.get("candidates", [])}
    pareto_rows = []
    for pid in role.get("pareto", []):
        c = by_id.get(pid)
        if not c:
            continue
        tag = ' <span class="tag tag-front">pick</span>' if pick and pid == pick["id"] else ""
        endpoint_of = (
            f' <span class="of">via {esc(c.get("endpoint_provider"))}</span>'
            if c.get("endpoint_provider") else ""
        )
        intel = f'{c["intelligence"]:.1f}' if c.get("intelligence") is not None else "-"
        pareto_rows.append(
            f'<tr><th scope="row" class="text">{fit_model_name(ctx, c["id"], c["name"])}{tag}{endpoint_of}</th>'
            f'<td class="num">{c["score"]:.1f}</td>'
            f'<td class="num">{esc(fmt_cost(c["task_cost_usd"]))}</td>'
            f'<td class="num">{esc(intel)}</td>'
            f'<td class="text">{esc(c.get("effort") or "default")}</td></tr>'
        )
    pareto_table = ""
    if pareto_rows:
        pareto_table = f"""
<div class="fit-pareto-wrap">
  <h3 class="fit-h3">Role Pareto set <span class="of">{len(pareto_rows)} models · score vs cost per task</span></h3>
  <div class="table-wrap"><table class="mini fit-pareto"><caption class="sr-only">Pareto set for the {esc(name)} role</caption>
  <thead><tr><th scope="col">Model</th><th scope="col" class="num">Score</th><th scope="col" class="num">Cost/task</th><th scope="col" class="num">Intelligence</th><th scope="col">Effort</th></tr></thead>
  <tbody>{"".join(pareto_rows)}</tbody></table></div>
</div>"""
    return f"""
<section class="run" role="tabpanel" id="run-{esc(name)}" aria-labelledby="tab-{esc(name)}" data-run="{esc(name)}">
  <p class="run-blurb">{esc(blurb)}</p>
  <ul class="run-meta">{fit_role_meta(role)}</ul>
  <figure class="chart fit-chart-wrap">
    <figcaption>
      <span class="chart-title">Intelligence vs cost per task · {esc(name)}</span>
      {fit_legend(prev)}
    </figcaption>
    {chart}
  </figure>
  {fit_previous_note(prev)}
  <div class="fit-role-grid">
    {pick_html}
    {pareto_table}
  </div>
</section>"""


def render_fit_global_panel(ctx, fit):
    chart_doc = fit["chart"]
    points = chart_doc["points"]
    frontier = chart_doc["frontier"]
    pick_ids = [p["id"] for p in points if p.get("roles_pick")]
    prev = fit_previous(ctx, fit)
    chart = render_fit_chart(
        "fit-all", points, frontier, pick_ids,
        "AA Intelligence Index against cost per task, all models", prev=prev,
    )
    by_id = {p["id"]: p for p in points}
    rows = []
    for pid in frontier:
        p = by_id.get(pid)
        if not p:
            continue
        roles = ", ".join(p.get("roles_pick") or []) or "—"
        endpoint_of = (
            f' <span class="of">via {esc(p.get("endpoint_provider"))}</span>'
            if p.get("endpoint_provider") else ""
        )
        rows.append(
            f'<tr><th scope="row" class="text">{fit_model_name(ctx, p["id"], p["name"])}{endpoint_of}</th>'
            f'<td class="num">{p["intelligence"]:.1f}</td>'
            f'<td class="num">{esc(fmt_cost(p["cost_per_task_usd"]))}</td>'
            f'<td class="num">{esc(fmt_price(p.get("price_blended_usd")))}</td>'
            f'<td class="text">{esc(p.get("effort") or "default")}</td>'
            f'<td class="text">{esc(COST_SOURCE_LABELS.get(p.get("cost_source"), p.get("cost_source") or "-"))}</td>'
            f'<td class="text">{esc(roles)}</td></tr>'
        )
    table = ""
    if rows:
        table = f"""
<div class="fit-pareto-wrap">
  <h3 class="fit-h3">Intelligence-cost frontier <span class="of">{len(rows)} models{f", AA v{esc(fit['aa_index_version'])}" if fit.get("aa_index_version") else ""}</span></h3>
  <div class="table-wrap"><table class="mini fit-pareto"><caption class="sr-only">Models on the intelligence-cost frontier</caption>
  <thead><tr><th scope="col">Model</th><th scope="col" class="num">Intelligence</th><th scope="col" class="num">Cost/task</th><th scope="col" class="num">Blended $/M</th><th scope="col">Effort</th><th scope="col">Cost source</th><th scope="col">Picked for</th></tr></thead>
  <tbody>{"".join(rows)}</tbody></table></div>
</div>"""
    return f"""
<section class="run" role="tabpanel" id="run-all" aria-labelledby="tab-all" data-run="all">
  <p class="run-blurb">The chart plots every model in the modelfit catalog that has an AA Intelligence Index and a positive cost per task. The line connects the models on the intelligence-cost frontier. Ringed points are role picks for at least one role.</p>
  <figure class="chart fit-chart-wrap">
    <figcaption>
      <span class="chart-title">Intelligence vs cost per task · all models</span>
      {fit_legend(prev)}
    </figcaption>
    {chart}
  </figure>
  {fit_previous_note(prev)}
  {table}
</section>"""


def render_uncensored_section(ctx, fit):
    unc = fit.get("uncensored") or {}
    models = unc.get("models") or []
    roles = unc.get("roles") or {}
    if not models and not roles:
        return ""
    rows = []
    for m in models:
        price = m.get("price") or {}
        ctx_v = m.get("context")
        ctx_txt = (f"{ctx_v / 1e6:.0f}M" if ctx_v >= 1e6 else f"{ctx_v / 1000:.0f}K") if isinstance(ctx_v, (int, float)) else "—"
        picked = m.get("picks_roles") or []
        pareto_extra = [r for r in (m.get("pareto_roles") or []) if r not in picked]
        bits = []
        if picked:
            bits.append(f'<b>pick: {esc(", ".join(picked))}</b>')
        if pareto_extra:
            bits.append(esc("Pareto: " + ", ".join(pareto_extra)))
        if bits:
            roles_txt = " · ".join(bits)
        elif m.get("note"):
            roles_txt = f'<span class="of">{esc(m["note"])}</span>'
        elif m.get("provider") == "venice":
            roles_txt = '<span class="of">not on a role Pareto set</span>'
        else:
            roles_txt = "—"
        score_txt = f'{m["best_score"]:.1f}' if m.get("best_score") is not None else "—"
        rows.append(
            f'<tr><th scope="row" class="text">{esc(m.get("name") or m["id"])}'
            f'<span class="of"><code>{esc(m.get("selector") or m["id"])}</code></span>'
            f'<span class="of">{esc(m.get("provider") or "—")} &middot; base {esc(m.get("base_model") or "—")}</span></th>'
            f'<td class="num">{esc(ctx_txt)}</td>'
            f'<td class="text">{"yes" if m.get("reasoning") else "no"}</td>'
            f'<td class="num">{esc(fmt_cost(price.get("in")))} / {esc(fmt_cost(price.get("out")))}</td>'
            f'<td class="num">{esc(fmt_cost(m.get("price_blended_usd")))}</td>'
            f'<td class="num">{esc(score_txt)}</td>'
            f'<td class="text">{roles_txt}</td></tr>'
        )
    model_table = ""
    if rows:
        model_table = f"""
  <div class="table-wrap"><table class="results fit-uncensored" aria-label="Uncensored and abliterated models">
  <caption class="sr-only">Uncensored and abliterated models with prices and modelfit role results</caption>
  <colgroup><col style="width:33%"><col style="width:8%"><col style="width:10%"><col style="width:13%"><col style="width:11%"><col style="width:9%"><col style="width:16%"></colgroup>
  <thead><tr><th scope="col" class="text">Model</th><th scope="col" class="num">Context</th><th scope="col" class="text">Reasoning</th><th scope="col" class="num">In / Out $/M</th><th scope="col" class="num">Blended $/M</th><th scope="col" class="num">Score</th><th scope="col" class="text">Roles</th></tr></thead>
  <tbody>{"".join(rows)}</tbody></table></div>"""
    cards = []
    relaxed_roles = []
    for role in ("default", "impl", "smol", "slow", "plan", "advisor", "task", "memory"):
        entry = roles.get(role)
        if not entry:
            continue
        if entry.get("relaxed"):
            relaxed_roles.append(role)
        pick = entry.get("pick") or {}
        pareto = entry.get("pareto") or []
        unit = pick.get("unit") or "usd_per_m"
        p_list = []
        for item in pareto[:8]:
            p_unit = item.get("unit") or unit
            p_list.append(
                f'<li><code>{esc(item.get("selector") or item.get("id"))}</code>'
                f'<span class="prov-score">{item.get("score", 0):.1f}</span>'
                f'<span class="prov-price">{esc(fmt_effective_price(p_unit, item.get("price_blended") if item.get("price_blended") is not None else item.get("price")))}</span></li>'
            )
        more = f'<li class="prov-more">+{len(pareto) - 8} more on the frontier</li>' if len(pareto) > 8 else ""
        effort = f' &middot; effort {esc(pick.get("effort"))}' if pick.get("effort") else ""
        cards.append(f"""
<article class="prov-role">
  <h3>{esc(role)}</h3>
  <p class="prov-pick"><code>{esc(pick.get("selector") or "no eligible model")}</code></p>
  <p class="prov-meta">score {pick.get("score", 0):.1f} &middot; {esc(fmt_effective_price(unit, pick.get("price_blended") if pick.get("price_blended") is not None else pick.get("price")))}{effort} &middot; {entry.get("eligible", 0)} eligible</p>
  <ul class="prov-pareto">{"".join(p_list)}{more}</ul>
</article>""")
    role_grid = f'<div class="prov-roles">{"".join(cards)}</div>' if cards else ""
    relaxed_note = (
        f'<p class="fine">For {esc(", ".join(relaxed_roles))}, no variant met every requirement. The requirements were relaxed for these roles.</p>' 
        if relaxed_roles else ""
    )
    note_items = [n for n in (unc.get("notes") or []) if "relaxed constraints" not in str(n)]
    notes = "".join(f'<li>{esc(n)}</li>' for n in note_items[:4])
    return f"""
<section class="wrap block" id="uncensored" aria-label="Uncensored models">
  <h2>Uncensored models <span class="of">separate from the standard picks above</span></h2>
  <p class="lead">{esc(unc.get("scope") or "")}</p>
  {model_table}
  {role_grid}
  {relaxed_note}
  {f'<ul class="fine">{notes}</ul>' if notes else ""}
  <p class="fine">Provider data: <a href="/api/v1/providers/venice.json">/api/v1/providers/venice.json</a> &middot; <a href="/subscriptions/">subscriptions and provider Pareto sets</a>. Uncensored results are also in <a href="/api/v1/fit.json">fit.json</a>.</p>
</section>"""


def roles_page(ctx, fit):
    prev_path = DATA / "fit-previous.json"
    ctx["fit_previous"] = json.loads(prev_path.read_text()) if prev_path.exists() else None
    roles = fit.get("roles", [])
    chart_doc = fit.get("chart", {})
    points = chart_doc.get("points", [])
    frontier = chart_doc.get("frontier", [])
    if not roles or not points:
        return
    tabs = [f'<button type="button" role="tab" id="tab-all" aria-controls="run-all" aria-selected="true" data-run="all">All models<span class="tab-n">{len(points)}</span></button>']
    panels = [render_fit_global_panel(ctx, fit)]
    for i, role in enumerate(roles):
        name = role["name"]
        n = len(role["chart"]["points"])
        tabs.append(
            f'<button type="button" role="tab" id="tab-{esc(name)}" aria-controls="run-{esc(name)}" '
            f'aria-selected="false" data-run="{esc(name)}">{esc(name)}<span class="tab-n">{n}</span></button>'
        )
        panels.append(render_fit_role_panel(ctx, fit, role))

    method = fit.get("method", {})
    unc = fit.get("uncensored") or {}
    unc_models = unc.get("models") or []
    uncensored_html = render_uncensored_section(ctx, fit)
    defs = "".join(
        f'<div><dt>{esc(label)}</dt><dd>{esc(method[key])}</dd></div>'
        for label, key in (
            ("Profile and roles", "roles"),
            ("Role score", "score"),
            ("Role pick", "pick"),
            ("Endpoint prices", "endpoint_pricing"),
            ("Intelligence", "intelligence"),
            ("Cost per task", "cost_per_task"),
            ("Role Pareto set", "role_pareto"),
            ("Intelligence–cost frontier", "chart_pareto"),
            ("Calibration", "calibration"),
            ("Uncensored models", "uncensored"),
        )
        if method.get(key)
    )
    cal = fit.get("calibration", {})
    cal_roles = cal.get("roles", {})
    cal_bits = []
    for bucket in ("main", "subagent", "advisor", "memory"):
        b = cal_roles.get(bucket)
        if not b or not b.get("tokens_per_task"):
            continue
        tp = b["tokens_per_task"]
        cal_bits.append(
            f'{bucket}: {tp.get("p50", 0):,.0f} tokens per task (median), {tp.get("p90", 0):,.0f} tokens per task (90th percentile)'
        )
    cal_text = (
        f'Calibrated on {cal.get("window_days") or "?"} days of local omp and opencode sessions'
        + (f', updated {cal["updated_at"][:10]}' if cal.get("updated_at") else "")
        + (f': {"; ".join(cal_bits)}.' if cal_bits else ".")
    )
    attribution = "".join(
        f'<li><a href="{esc(a["url"])}" rel="noopener">{esc(a["name"])}</a>: {esc(a["note"])}</li>'
        for a in fit.get("attribution", [])
    )
    by_id = {p["id"]: p for p in points}
    top = by_id.get(frontier[-1]) if frontier else None
    low = by_id.get(frontier[0]) if frontier else None
    desc = (
        f"Which model to use for each coding-agent role: main, implementation, cheap helper, planning. {len(points)} models by intelligence and cost per task."
    )
    title = "Best model for OpenCode and omp by role, with cost per task"
    role_picks = {role["name"]: role.get("pick") for role in roles}
    og = og_card(
        "og/roles.png", f'Agent roles, {(fit.get("catalog_generated_at") or "")[:10]}', ["Which model", "for which agent role"],
        f"{len(points)} models by intelligence and cost per task, {len(roles)} roles for omp and opencode",
        [(name, clip_name(role_picks[name]["name"]), f'{fmt_cost(role_picks[name]["task_cost_usd"])} per task') for name in ("default", "smol", "plan") if role_picks.get(name)],
        f'{ctx["host"]}/roles/',
    )
    stats = f"""
    <dl class="stats{' stats-5' if unc_models else ''}">
      <div><dt>Models in catalog</dt><dd>{fit.get("catalog_models", 0)}</dd></div>
      <div><dt>Roles</dt><dd>{len(roles)}</dd></div>
      <div><dt>Intelligence points</dt><dd>{len(points)}</dd></div>
      <div><dt>Frontier models</dt><dd>{len(frontier)}</dd></div>
      {f'<div><dt>Uncensored models</dt><dd>{len(unc_models)}</dd></div>' if unc_models else ""}
    </dl>"""
    catalog_date = (fit.get("catalog_generated_at") or "")[:10]
    carried = fit.get("carried_aa") or []
    carried_note = (
        f'<p class="fine">Artificial Analysis no longer lists {esc(" and ".join([", ".join(c["name"] for c in carried[:-1]), carried[-1]["name"]] if len(carried) > 1 else [carried[0]["name"]]))}. '
        f'These models are still on OpenRouter, so the page keeps their last AA Intelligence Index and cost per task, '
        f'measured on {esc(min(c["as_of"] or "" for c in carried)[:10])}.</p>'
        if carried else ""
    )
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Agent roles</p>
  <p class="eyebrow">Scores from the modelfit catalog{f", updated {esc(catalog_date)}" if catalog_date else ""}</p>
  <h1>Models by role, with Pareto sets and cost per task</h1>
  <p class="lead">The role names are the omp and opencode roles: default, impl, smol, slow, plan, advisor, task and memory. Modelfit scores each model for each role from public benchmark data. The profile is <code>{esc(fit.get("profile") or "openrouter-parreto")}</code>. The chart plots the AA (Artificial Analysis) Intelligence Index against cost per task. The line connects the models on the Pareto frontier. Effort is the reasoning-effort setting requested from the model for that role.{' <a href="#uncensored">Uncensored models</a> are listed separately below.' if uncensored_html else ""}</p>
  {stats}
  <p class="fine">Data: <a href="/api/v1/fit.json">fit.json</a> &middot; profile {esc(fit.get("profile") or "")} &middot; catalog {esc(fit.get("catalog_generated_at") or "unknown")}. The frozen benchmark data is in the <a href="/overall/">overall index</a>; this page uses the modelfit catalog snapshot. See also the <a href="/subscriptions/">AI subscription value ranking and per-provider Pareto models</a>.</p>
  {carried_note}
</section>
<section class="wrap block results" aria-labelledby="fit-h">
  <h2 id="fit-h">Intelligence vs cost per task</h2>
  <div class="tabs" role="tablist" aria-label="Roles">{"".join(tabs)}</div>
  {"".join(panels)}
  <p class="fine">Hover a point for intelligence, cost per task, blended price, effort and role score. Click a tab or use the arrow keys to switch roles.</p>
</section>
{uncensored_html}
<section class="wrap block">
  <h2>How it is computed</h2>
  <dl class="defs">{defs}</dl>
  <p class="fine">{esc(cal_text)}</p>
  <h3>Sources</h3>
  <ul class="fine">{attribution}</ul>
</section>"""
    files = [(f"{API}/fit.json", "application/json")]
    ds = dataset_ld(
        ctx, "Model roles and Pareto sets from the modelfit catalog",
        f'{method.get("roles", "")} {method.get("cost_per_task", "")} Covers {len(points)} models with an intelligence point, {len(frontier)} on the intelligence-cost frontier, and {len(roles)} roles.'
        + (f' Also lists {len(unc_models)} uncensored and abliterated models separately.' if unc_models else ""),
        "/roles/", (fit.get("catalog_generated_at") or "")[:10] or None, files,
        ["AA Intelligence Index", "cost per task, USD", "role score", "role Pareto set", "intelligence-cost frontier", "uncensored models"],
        ["LLM model roles", "omp", "opencode", "modelfit", "Pareto frontier", "cost per task", "intelligence", "uncensored models", "abliterated models"],
        "modelfit percentile-normalized role scoring with hard requirements, AA Intelligence Index and measured or calibrated cost per task.",
    )
    write_page(ctx, "/roles/", title, desc, body, og, crumbs=[("Agent roles", "/roles/")], jsonld=[ds], lastmod=fit.get("catalog_generated_at"))


PROVIDER_LABELS = {
    "openrouter": "OpenRouter",
    "openai-codex": "OpenAI Codex (ChatGPT plan)",
    "anthropic": "Anthropic",
    "zai": "Z.ai GLM Coding Plan",
    "commandcode": "Command Code",
    "opencode-go": "OpenCode Go",
    "venice": "Venice AI",
    "succ": "Succ",
    "tachyon": "Tachyon",
    "subq": "SubQ",
}

PRICING_UNIT_LABELS = {
    "usd_per_m": "USD / 1M blended tokens",
    "allowance_fraction_per_m": "share of monthly allowance / 1M tokens",
    "credits_per_m": "credits / 1M blended tokens",
}


def fmt_multiple(value):
    if value is None:
        return "—"
    if value >= 100:
        return f"{value:.0f}x"
    if value >= 10:
        return f"{value:.1f}x"
    return f"{value:.2f}x"


def fmt_effective_price(unit, value):
    if value is None:
        return "—"
    if unit == "allowance_fraction_per_m":
        return f"{value * 100:.3f}%/1M"
    if unit == "credits_per_m":
        return f"{value:.1f} cr/1M"
    if value == 0:
        return "free"
    return f"{fmt_cost(value)}/1M"


def subscription_label(sub):
    if sub.get("label"):
        return sub["label"]
    provider = sub.get("provider_label") or sub.get("provider") or ""
    plan = sub.get("plan") or ""
    if provider and plan.lower().startswith(provider.lower()):
        return plan
    return f"{provider} {plan}".strip()


def subscription_included_text(sub):
    inc = sub.get("included") or {}
    kind = inc.get("kind")
    if kind == "credit_pool":
        bits = [f"${inc.get('monthly_credit_usd', 0):g} credits/mo"]
        if inc.get("five_hour_credit_usd") is not None:
            bits.append(f"5h ${inc['five_hour_credit_usd']:g}")
        if inc.get("weekly_credit_usd") is not None:
            bits.append(f"wk ${inc['weekly_credit_usd']:g}")
        return ", ".join(bits)
    if kind == "per_model_allowance":
        bits = [f"${inc.get('monthly_allowance_usd', 0):g} max/model"]
        if inc.get("free_models"):
            bits.append(f"+{inc['free_models']} free")
        return ", ".join(bits)
    if kind == "weekly_credits":
        return f"{inc.get('weekly_credits', 0):,} credits/wk (~{inc.get('monthly_credits_equiv', 0):,}/mo)"
    return "—"


def render_subscription_chart(subs):
    rows = sorted(subs, key=lambda s: (-(s.get("best_direct_multiple") or 0), -(s.get("list_multiple") or 0), s.get("id", "")))
    if not rows:
        return ""
    W, left, right = 940, 260, 74
    plot = W - left - right
    row_h, top = 42, 46
    max_val = max(max((s.get("list_multiple") or 0), (s.get("best_direct_multiple") or 0)) for s in rows) or 1
    H = top + len(rows) * row_h + 34
    scale = lambda v: max(0.0, plot * float(v or 0) / max_val)
    step = 1
    for cand in (1, 2, 5, 10, 20, 25, 50, 100):
        if max_val / cand <= 8:
            step = cand
            break
    ticks = []
    v = 0
    while v <= max_val + step * 0.5:
        ticks.append(v)
        v += step
    out = [
        f'<svg class="chart-svg sub-chart" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" aria-labelledby="sub-chart-title sub-chart-desc">',
        '<title id="sub-chart-title">Subscription value multiple versus direct API pricing</title>',
        '<desc id="sub-chart-desc">Horizontal bars compare each subscription plan: included usage at provider list prices versus included usage at the cheapest direct API price, both divided by the monthly plan price.</desc>',
    ]
    for tick in ticks:
        x = left + scale(tick)
        out.append(f'<line class="grid" x1="{x:.1f}" y1="{top - 8}" x2="{x:.1f}" y2="{top + len(rows) * row_h - 4}"/>')
        out.append(f'<text class="tick" x="{x:.1f}" y="{top - 16}" text-anchor="middle">{tick:g}x</text>')
    out.append(f'<line class="axis" x1="{left}" y1="{top - 8}" x2="{left}" y2="{top + len(rows) * row_h - 4}"/>')
    for i, sub in enumerate(rows):
        y = top + i * row_h
        name = subscription_label(sub)
        list_v = sub.get("list_multiple") or 0
        best_v = sub.get("best_direct_multiple") or 0
        w_list, w_best = scale(list_v), scale(best_v)
        tip = (
            f"{name}: list {list_v:.2f}x, best direct {best_v:.2f}x, "
            f"${sub.get('price_usd')}/{sub.get('period', 'month')}, break-even {sub.get('break_even_pct', 0):.1f}%"
        )
        out.append(f'<g class="sub-row"><title>{esc(tip)}</title>')
        out.append(f'<text class="sub-plan" x="{left - 10}" y="{y + 17}" text-anchor="end">{esc(name)}</text>')
        out.append(f'<rect class="bar-list" x="{left}" y="{y + 3}" width="{max(w_list, 1):.1f}" height="10" rx="3"/>')
        out.append(f'<rect class="bar-best" x="{left}" y="{y + 17}" width="{max(w_best, 1):.1f}" height="10" rx="3"/>')
        out.append(f'<text class="sub-val" x="{left + w_best + 7:.1f}" y="{y + 26}">{best_v:.1f}x</text>')
        out.append(f'<text class="sub-val sub-val-list" x="{left + w_list + 7:.1f}" y="{y + 12}">{list_v:.1f}x</text>')
        out.append('</g>')
    out.append('</svg>')
    return "\n".join(out)


def render_subscription_table(subs):
    rows = []
    for sub in subs:
        rank = sub.get("rank", 0)
        best = sub.get("best_direct_multiple") or 0
        med = sub.get("median_direct_multiple") or 0
        lst = sub.get("list_multiple") or 0
        be = sub.get("break_even_pct")
        bm = sub.get("best_model") or {}
        label = subscription_label(sub)
        badge = ' <span class="tag tag-front">Best value</span>' if rank == 1 else ""
        src = bm.get("direct_source") or ""
        rows.append(
            f'<tr>'
            f'<td class="num" data-v="{rank}">{rank}</td>'
            f'<th scope="row" class="text"><span class="sub-name">{esc(label)}</span>{badge}'
            f'<span class="sub-sub">{esc(subscription_included_text(sub))}</span></th>'
            f'<td class="num" data-v="{sub.get("price_usd", 0)}">${sub.get("price_usd", 0):g}<span class="of">/{"member" if sub.get("period") == "member_month" else "mo"}</span></td>'
            f'<td class="num" data-v="{lst:.2f}">{fmt_multiple(lst)}</td>'
            f'<td class="num" data-v="{best:.2f}" title="Best direct multiple: included usage at the cheapest direct API price on OpenRouter or tracked providers, for the best priced model in this plan">{fmt_multiple(best)}<span class="of">{esc(src)}</span></td>'
            f'<td class="num" data-v="{med:.2f}">{fmt_multiple(med)}</td>'
            f'<td class="num" data-v="{be if be is not None else 0}">{f"{be:.1f}%" if be is not None else "—"}</td>'
            f'<td class="text">{esc(bm.get("name") or "—")}</td>'
            f'</tr>'
        )
    return f"""
<div class="table-wrap"><table class="results sub-ranking" aria-label="AI subscription value ranking">
<caption class="sr-only">AI and LLM coding subscription plans ranked by how many times the monthly fee returns in included usage at the best direct API price.</caption>
<thead><tr>
<th scope="col" class="num"><button type="button" class="sort" data-type="num">Rank</button></th>
<th scope="col" class="text"><button type="button" class="sort" data-type="text">Subscription</button></th>
<th scope="col" class="num"><button type="button" class="sort" data-type="num">Price</button></th>
<th scope="col" class="num" title="Included usage at the subscription provider's list prices divided by the monthly price"><button type="button" class="sort" data-type="num">List value</button></th>
<th scope="col" class="num" title="Included usage at the cheapest direct API price on OpenRouter and tracked providers, divided by the monthly price"><button type="button" class="sort" data-type="num">Best direct</button></th>
<th scope="col" class="num" title="Median best-direct multiple across the plan's priced models"><button type="button" class="sort" data-type="num">Median direct</button></th>
<th scope="col" class="num" title="Share of included usage you must actually use to beat paying directly"><button type="button" class="sort" data-type="num">Break-even</button></th>
<th scope="col" class="text">Best model</th>
</tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>"""


def render_direct_prices_table(direct_prices):
    rows = []
    for row in direct_prices[:30]:
        pct = row.get("direct_vs_list_pct")
        free = row.get("direct_usd_per_m") == 0
        pct_txt = "free" if free else (f"{pct:.0f}% cheaper" if pct is not None and pct > 0 else "same")
        rows.append(
            f'<tr><th scope="row" class="text">{esc(row.get("model") or row.get("name"))}<span class="of">{esc(row.get("name") or "")}</span></th>'
            f'<td class="text">{esc(row.get("direct_source") or "OpenRouter")}</td>'
            f'<td class="num" data-v="{row.get("direct_usd_per_m", 0)}">{esc(fmt_cost(row.get("direct_usd_per_m")))}</td>'
            f'<td class="num" data-v="{row.get("list_usd_per_m", 0)}">{esc(fmt_cost(row.get("list_usd_per_m")))}</td>'
            f'<td class="num" data-v="{pct if pct is not None else 0}">{esc(pct_txt)}<span class="of">vs provider list</span></td></tr>'
        )
    if not rows:
        return ""
    return f"""
<div class="table-wrap"><table class="results sub-direct" aria-label="Cheapest direct API prices versus subscription provider list prices">
<caption class="sr-only">Cheapest direct API price found for models used in subscriptions and how much it saves against paying the subscription provider's list price.</caption>
<thead><tr><th scope="col" class="text">Model</th><th scope="col" class="text">Cheapest direct</th><th scope="col" class="num">Direct $/M</th><th scope="col" class="num">Provider list $/M</th><th scope="col" class="num">Saving</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>"""


def render_provider_pareto_panels(providers_doc):
    providers = providers_doc.get("providers", {})
    usable = [(pid, p) for pid, p in providers.items() if p.get("roles") and p.get("models")]
    if not usable:
        return "", []
    tabs = []
    panels = []
    for i, (pid, entry) in enumerate(usable):
        label = PROVIDER_LABELS.get(pid, pid)
        selected = i == 0
        tabs.append(
            f'<button type="button" role="tab" id="tab-prov-{esc(pid)}" aria-controls="run-prov-{esc(pid)}" '
            f'aria-selected="{"true" if selected else "false"}" data-run="prov-{esc(pid)}">{esc(label)}<span class="tab-n">{len(entry.get("models") or [])}</span></button>'
        )
        roles = entry.get("roles") or {}
        cards = []
        for role in ("default", "impl", "smol", "slow", "plan", "advisor", "task", "memory"):
            r = roles.get(role)
            if not r:
                continue
            pick = r.get("pick") or {}
            pareto = r.get("pareto") or []
            unit = pick.get("unit") or entry.get("pricing_unit")
            p_list = []
            for item in pareto[:8]:
                p_unit = item.get("unit") or unit
                p_list.append(
                    f'<li><code>{esc(item.get("selector") or item.get("id"))}</code>'
                    f'<span class="prov-score">{item.get("score", 0):.1f}</span>'
                    f'<span class="prov-price">{esc(fmt_effective_price(p_unit, item.get("price_blended") if item.get("price_blended") is not None else item.get("price")))}</span></li>'
                )
            more = f'<li class="prov-more">+{len(pareto) - 8} more on the frontier</li>' if len(pareto) > 8 else ""
            cards.append(f"""
<article class="prov-role">
  <h3>{esc(role)}</h3>
  <p class="prov-pick"><code>{esc(pick.get("selector") or "no eligible model")}</code></p>
  <p class="prov-meta">score {pick.get("score", 0):.1f} &middot; {esc(fmt_effective_price(unit, pick.get("price_blended") if pick.get("price_blended") is not None else pick.get("price")))} &middot; {r.get("eligible", 0)} eligible</p>
  <ul class="prov-pareto">{"".join(p_list)}{more}</ul>
</article>""")
        sources = "".join(
            (f'<a href="{esc(src.get("url"))}" rel="noopener">{esc(src.get("kind") or "source")}</a> '
             if src.get("url") else f'<span>{esc(src.get("kind") or "source")}</span> ')
            for src in (entry.get("sources") or [])
        )
        notes = "".join(f'<li>{esc(note)}</li>' for note in (entry.get("notes") or [])[:4])
        promos = "".join(
            f'<li>{esc(p.get("id") or p.get("model") or "promo")}'
            + (f' · {p.get("percent")}% off' if p.get("percent") else "")
            + (f' · until {esc(p.get("expires_at"))}' if p.get("expires_at") else "")
            + '</li>'
            for p in (entry.get("promos") or [])[:4]
        )
        panels.append(f"""
<section class="run prov-panel" role="tabpanel" id="run-prov-{esc(pid)}" data-run="prov-{esc(pid)}" aria-labelledby="tab-prov-{esc(pid)}"{" hidden" if not selected else ""}>
  <div class="prov-head">
    <h3>{esc(label)} <span class="of">Pareto models by role</span></h3>
    <ul class="run-meta">
      <li>unit: {esc(PRICING_UNIT_LABELS.get(entry.get("pricing_unit"), entry.get("pricing_unit") or "—"))}</li>
      <li>models: {len(entry.get("models") or [])} priced</li>
      <li>source: {sources or "—"}</li>
    </ul>
    {f'<ul class="prov-notes">{notes}</ul>' if notes else ""}
    {f'<ul class="prov-notes">{promos}</ul>' if promos else ""}
    <p class="fine">API: <a href="/api/v1/providers/{esc(pid)}.json"><code>GET /api/v1/providers/{esc(pid)}.json</code></a></p>
  </div>
  <div class="prov-roles">{"".join(cards)}</div>
</section>""")
    return f'<div class="tabs" role="tablist" aria-label="Providers">{"".join(tabs)}</div>{"".join(panels)}', [pid for pid, _ in usable]


def subscriptions_page(ctx, subs_doc, providers_doc):
    subs = subs_doc.get("subscriptions", [])
    if not subs:
        return
    base = ctx["base"].rstrip("/")
    top = subs[0]
    all_provider_ids = sorted((providers_doc or {}).get("providers", {}).keys())
    provider_panels, provider_ids = render_provider_pareto_panels(providers_doc or {})
    chart = render_subscription_chart(subs)
    table = render_subscription_table(subs)
    direct_table = render_direct_prices_table(subs_doc.get("direct_prices", []))
    legend = '<span class="legend"><svg class="key" width="22" height="10" aria-hidden="true"><rect x="1" y="1" width="20" height="8" rx="2" class="key-list"/></svg>List value <svg class="key" width="22" height="10" aria-hidden="true"><rect x="1" y="1" width="20" height="8" rx="2" class="key-best"/></svg>Best direct value</span>'
    method = subs_doc.get("method", {})
    defs = "".join(
        f'<div><dt>{esc(label)}</dt><dd>{esc(method[key])}</dd></div>'
        for label, key in (
            ("List multiple", "list_multiple"),
            ("Best direct multiple", "best_direct_multiple"),
            ("Median direct multiple", "median_direct_multiple"),
            ("Break-even usage", "break_even"),
            ("Direct blended price", "direct_price"),
            ("Z.ai off-peak", "off_peak"),
            ("Monthly limits", "limits"),
        )
        if method.get(key)
    )
    provider_method = (providers_doc or {}).get("method", {})
    provider_defs = "".join(
        f'<div><dt>{esc(label)}</dt><dd>{esc(provider_method[key])}</dd></div>'
        for label, key in (
            ("Provider pricing units", "pricing"),
            ("Role profiles", "profiles"),
            ("Provider Pareto sets", "pareto"),
            ("Provider picks", "pick"),
            ("Units", "units"),
        )
        if provider_method.get(key)
    )
    faq = [
        (
            "Are AI coding subscriptions worth it compared to paying direct API prices?",
            f"A subscription costs less than direct payment when the share of the included usage that you use exceeds the break-even share. {subscription_label(top)} has a best direct multiple of {fmt_multiple(top.get('best_direct_multiple'))} at a price of ${top.get('price_usd'):g} per month. You must use {top.get('break_even_pct', 0):.1f}% of the included allowance for this plan to cost less than direct payment. The ranking compares {len(subs)} plans from {len({s.get('provider') for s in subs})} providers.",
        ),
        (
            "Which AI coding subscription gives the best value right now?",
            f"In this snapshot, {subscription_label(top)} has the highest best direct multiple: {fmt_multiple(top.get('best_direct_multiple'))} against the cheapest direct API price. Its list multiple is {fmt_multiple(top.get('list_multiple'))}. The ranking uses plan credits, per-model allowances and provider prices collected on {(subs_doc.get('generated_at') or '')[:10]}.",
        ),
        (
            "How does OpenCode Go compare with direct OpenRouter prices?",
            "OpenCode Go gives per-model monthly allowances in USD at list prices. The Go plan costs $10 per month and the Go Plus plan costs $40. The value depends on the model because each model has a different allowance and a different direct price. The table shows the best model and the median model in the plan.",
        ),
        (
            "How do Command Code credits compare with paying per token?",
            "Command Code plans include a monthly credit pool spent at model API rates, plus per-model allowances and automatic deals. On the GOAT and Pro plans the pool provides 100 to 110 dollars of usage for a price of 10 to 20 dollars per month. The multiple against direct API prices is lower when OpenRouter lists the same model at a lower price. Free promo models are excluded from the multiple.",
        ),
        (
            "Is the Z.ai GLM Coding Plan cheaper than direct GLM API pricing?",
            "Yes. The Lite, Pro and Max plans give weekly credit allowances of 10,000, 60,000 and 140,000 credits. The table shows the multiple at standard rates and the off-peak ceiling multiple. Off-peak hours (outside Monday to Friday 14:00-18:00 UTC+8) halve the credit rate and double the allowance.",
        ),
        (
            "What are the cheapest direct API prices for the same models?",
            "We value each subscription model at the lowest blended direct price found across the modelfit catalog (OpenRouter list prices) and every tracked provider's direct API price. The direct price table shows the cheapest source per model and the discount against the subscription provider's list price.",
        ),
        (
            "What is the provider Pareto frontier API?",
            f"Every provider has an API file: <a href=\"/api/v1/providers.json\">/api/v1/providers.json</a> lists all providers, and /api/v1/providers/{'{provider}'}.json returns one provider. Each role contains the role pick and the Pareto set of eligible models, where a model is on the frontier when no other eligible model has both a higher role score and a lower effective price in that provider's billing unit.",
        ),
        (
            "What is not included in the subscription value multiple?",
            "Monthly prices are list prices; annual and quarterly discounts are excluded. Free promo models and one-off promos are excluded from the multiples. Rolling 5-hour and weekly limits can prevent you from using the full monthly allowance. Peak-hour pricing can reduce the effective allowance. The break-even column shows the minimum share of the allowance you must use.",
        ),
    ]
    faq_html = "".join(f'<details class="faq"><summary>{esc(q)}</summary><p>{a}</p></details>' for q, a in faq)
    faq_ld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": re.sub(r"<[^>]+>", "", a)}} for q, a in faq],
    }
    item_list_ld = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": "AI and LLM subscription value ranking",
        "itemListOrder": "https://schema.org/ItemListOrderDescending",
        "numberOfItems": len(subs),
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": sub.get("rank", i + 1),
                "name": subscription_label(sub),
                "url": f"{base}/subscriptions/#subscriptions",
            }
            for i, sub in enumerate(subs)
        ],
    }
    provider_section = ""
    if provider_panels:
        provider_section = f"""
<section class="wrap block" id="providers" aria-labelledby="providers-h">
  <div class="section-head">
    <h2 id="providers-h">Pareto models by provider</h2>
    <p class="caveat">Effective prices use each provider's own billing unit: USD per 1M tokens, share of monthly allowance, or Z.ai credits. Free promo models and time-of-day rates are included as collected.</p>
  </div>
  {provider_panels}
  <p class="fine">API: <a href="{esc(base)}/api/v1/providers.json"><code>GET /api/v1/providers.json</code></a> &middot; per provider: <code>GET /api/v1/providers/{{provider}}.json</code> &middot; {esc(len(all_provider_ids))} provider files.</p>
</section>"""
    stats_html = f"""
    <dl class="stats">
      <div><dt>Plans ranked</dt><dd>{len(subs)}</dd></div>
      <div><dt>Best value plan</dt><dd>{esc(subscription_label(top))}</dd></div>
      <div><dt>Best direct multiple</dt><dd>{esc(fmt_multiple(top.get("best_direct_multiple")))}</dd></div>
      <div><dt>Providers tracked</dt><dd>{len(all_provider_ids)}</dd></div>
    </dl>"""
    title = "AI coding subscriptions ranked by value against API prices"
    description = (
        f"{len(subs)} AI coding plans ranked by included usage at API prices. {subscription_label(top)} leads: "
        f"{fmt_multiple(top.get('best_direct_multiple'))} its ${top.get('price_usd', 0):g} price. Quotas, credits and break-even point for each plan."
    )
    og = og_card(
        "og/subscriptions.png", f'Subscriptions, {(subs_doc.get("generated_at") or "")[:10]}', ["Which AI coding plan", "gives the most usage"],
        f"{len(subs)} plans: included usage at API prices, divided by the plan price",
        [(f"#{i + 1}", clip_name(subscription_label(x)), f'{fmt_multiple(x.get("best_direct_multiple"))} for ${x.get("price_usd", 0):g}') for i, x in enumerate(subs[:3])],
        f'{ctx["host"]}/subscriptions/',
    )
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Subscriptions</p>
  <p class="eyebrow">Updated {esc((subs_doc.get('generated_at') or '')[:10])}</p>
  <h1>AI coding subscription value compared with direct API prices</h1>
  <p class="lead">Each plan is compared with direct payment at OpenRouter prices and at provider API prices. The value multiple is the included usage, valued at direct prices, divided by the monthly plan price. A multiple of 2 means the included usage has a direct-price value of twice the monthly plan price.</p>
  <p><a href="/subscriptions/opencode-go/">OpenCode Go limits for each model</a></p>
  {stats_html}
  <p class="fine">From {len(subs)} plans across {len({s.get('provider') for s in subs})} providers: {esc(", ".join(sorted({s.get("provider_label") or s.get("provider") for s in subs})))}. Data: <a href="/api/v1/subscriptions.json">subscriptions.json</a>, <a href="/api/v1/providers.json">providers.json</a>; model fit in <a href="/roles/">Roles</a> and <a href="/overall/">Overall index</a>.</p>
</section>
<section class="wrap block" id="subscriptions" aria-label="Subscription value ranking">
  <div class="section-head">
    <h2>Subscription value ranking</h2>
    <p class="caveat">The best direct multiple is the included usage valued at the cheapest direct API price, divided by the monthly price. Break-even usage is the share of the included usage you must use for the subscription to cost less than direct payment.</p>
  </div>
  {table}
  <p class="fine">Click a column header to sort. List value uses the subscription provider's list prices. Best direct uses the cheapest direct API price for the same model. Median direct is the median multiple across the priced models in the plan. Free promo models are excluded from all multiples.</p>
</section>
<section class="wrap block" aria-label="Subscription value chart">
  <div class="section-head">
    <h2>Value multiple compared with direct payment</h2>
    <p class="caveat">Each plan has two bars. The first bar shows the included usage valued at provider list prices, divided by the monthly price. The second bar shows the included usage valued at the cheapest direct API price, divided by the monthly price.</p>
  </div>
  <figure class="chart sub-chart-wrap">
    <figcaption><span class="chart-title">Subscription value multiple · list vs best direct API price</span>{legend}</figcaption>
    {chart}
  </figure>
</section>
<section class="wrap block" aria-label="Cheapest direct API prices">
  <div class="section-head">
    <h2>Cheapest direct API prices vs subscription list prices</h2>
    <p class="caveat">Where the cheapest direct price is below the subscription provider's list price, the multiple against direct payment is lower than the list multiple. This table shows the cheapest direct source for each model.</p>
  </div>
  {direct_table}
  <p class="fine">Blended price = 4.5% uncached input + 95% cache read + 0.1% cache write + 0.4% output, matching the modelfit calibration token mix. A zero price is a free promo and is excluded from subscription multiples.</p>
</section>
{provider_section}
<section class="wrap block" id="method" aria-labelledby="method-h">
  <h2 id="method-h">How subscription value is calculated</h2>
  <dl class="defs">{defs}</dl>
  <h3 class="fit-h3">Provider economics and Pareto sets</h3>
  <dl class="defs">{provider_defs}</dl>
  <h3>Sources</h3>
  <ul class="fine">
    <li><a href="https://opencode.ai/go" rel="noopener">OpenCode Go plans</a> and <a href="https://opencode.ai/inference/go/v1/models" rel="noopener">models API</a>: plan prices and per-model monthly usage allowances.</li>
    <li><a href="https://commandcode.ai/docs/resources/pricing-limits" rel="noopener">Command Code pricing and deals</a>: plan credits, per-model allowances, free promos and time-of-day prices.</li>
    <li><a href="https://docs.z.ai/devpack/overview" rel="noopener">Z.ai GLM Coding Plan credits and multipliers</a> and <a href="https://z.ai/subscribe" rel="noopener">plan prices</a>: weekly credits, off-peak half rate and limited-time promo.</li>
    <li><a href="https://openrouter.ai/api/v1/models" rel="noopener">OpenRouter model list</a> via the modelfit catalog: best direct API list prices.</li>
  </ul>
</section>
<section class="wrap block" id="faq" aria-labelledby="faq-h">
  <h2 id="faq-h">Frequently asked questions: AI subscription value and LLM pricing</h2>
  {faq_html}
</section>"""
    files = [(f"{API}/subscriptions.json", "application/json"), (f"{API}/providers.json", "application/json"), (f"{API}/fit.json", "application/json")]
    ds = dataset_ld(
        ctx,
        "AI coding subscription value ranking and provider Pareto models",
        description,
        "/subscriptions/",
        (subs_doc.get("generated_at") or "")[:10] or None,
        files,
        ["subscription value multiple", "monthly subscription price USD", "included credits and allowances", "cheapest direct API price", "break-even usage percent", "Pareto models per provider"],
        ["AI subscription value", "LLM subscription ranking", "OpenCode Go", "Command Code", "GLM Coding Plan", "OpenRouter", "AI coding plan", "Pareto frontier"],
        "Live collection of provider plan prices, credits, per-model allowances, quotas, promos and direct API prices, converted to blended price per million tokens and compared per monthly fee.",
    )
    write_page(ctx, "/subscriptions/", title, description, body, og, crumbs=[("Subscriptions", "/subscriptions/")], jsonld=[ds, faq_ld, item_list_ld], lastmod=subs_doc.get("generated_at"))


BBEH_STAGES = [
    ("search100", "Search comparison, 100 tasks"),
    ("screen", "Effort screen, 20 tasks"),
    ("holdout", "Holdout, 80 tasks"),
    ("final", "Finalists, 100 tasks"),
    ("followup", "Follow-up, 16k cap, 20 tasks"),
]
BBEH_CSV_COLS = [
    "benchmark", "run", "model", "id", "config", "label", "stage", "tasks", "correct", "accuracy",
    "cost_usd", "cost_per_1k_tasks_usd", "truncated", "fallbacks", "reasoning_tokens", "output_tokens",
    "latency_p50_ms", "pareto",
]


def bbeh_flat_rows(bench):
    rows = []
    for a in bench["arms"]:
        for stage, _ in BBEH_STAGES:
            for r in a.get(stage, []):
                rows.append({
                    "benchmark": bench["id"],
                    "run": a["id"],
                    "model": a["name"],
                    "id": a["openrouter"],
                    "config": r["name"],
                    "label": r.get("label"),
                    "stage": stage,
                    "tasks": r["n"],
                    "correct": r["correct"],
                    "accuracy": r["accuracy"],
                    "cost_usd": round(r["usd"], 6),
                    "cost_per_1k_tasks_usd": r["cost_per_1k_tasks_usd"],
                    "truncated": r.get("truncated"),
                    "fallbacks": r.get("fallbacks"),
                    "reasoning_tokens": r.get("reasoning"),
                    "output_tokens": r.get("output"),
                    "latency_p50_ms": r.get("p50_ms") if stage == "search100" else r.get("ms"),
                    "pareto": r.get("pareto"),
                })
    return rows


def bbeh_models_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(BBEH_CSV_COLS)
    for r in rows:
        w.writerow(["" if r.get(k) is None else r.get(k) for k in BBEH_CSV_COLS])
    return buf.getvalue()


def bbeh_pick(a, key):
    fin = a["final"]
    if key == "best_accuracy":
        r = max(fin, key=lambda x: (x["correct"], -x["usd"]))
    elif key == "best_value":
        r = max(fin, key=lambda x: (x["accuracy"] / max(x["usd"], 1e-9)))
    else:
        r = min(fin, key=lambda x: (x["usd"], -x["correct"]))
    return {
        "model": a["name"], "id": a["openrouter"], "config": r["name"],
        "correct": r["correct"], "n": r["n"], "accuracy": r["accuracy"],
        "cost_usd": round(r["usd"], 6), "cost_per_1k_tasks_usd": r["cost_per_1k_tasks_usd"],
    }


def bbeh_api_payloads(bench, site, generated):
    base = site["url"].rstrip("/")
    bid = bench["id"]
    full = {k: v for k, v in bench.items() if k != "arms"}
    full.update({"schema": SCHEMA, "generated_at": generated, "arms": bench["arms"]})
    rows = bbeh_flat_rows(bench)
    pareto_doc = {
        "schema": SCHEMA,
        "generated_at": generated,
        "benchmark": bid,
        "objective": {"maximize": "accuracy", "minimize": "cost_per_1k_tasks_usd"},
        "eligibility": "Finalists on 100 tasks per model version. Each model version has its own frontier.",
        "runs": {
            a["id"]: [
                {"config": r["name"], "correct": r["correct"], "n": r["n"], "accuracy": r["accuracy"],
                 "cost_usd": round(r["usd"], 6), "cost_per_1k_tasks_usd": r["cost_per_1k_tasks_usd"]}
                for r in sorted((x for x in a["final"] if x.get("pareto")), key=lambda x: x["usd"])
            ]
            for a in bench["arms"]
        },
    }
    recommend = {
        "schema": SCHEMA,
        "generated_at": generated,
        "benchmark": bid,
        "scope": bench["comparability"],
        "rules": {
            "best_accuracy": "Highest correct answers on the 100-task finalists.",
            "best_value": "Highest accuracy per dollar among the 100-task finalists.",
            "cheapest": "Lowest estimated cost among the 100-task finalists; ties go to higher accuracy.",
        },
        "runs": {a["id"]: {k: bbeh_pick(a, k) for k in ("best_accuracy", "best_value", "cheapest")} for a in bench["arms"]},
    }
    index = {
        "schema": SCHEMA,
        "generated_at": generated,
        "site": base,
        "benchmarks": [{"id": bid, "title": bench["title"], "date": bench["date"], "runs": [a["id"] for a in bench["arms"]], "data": f"{base}{API}/benchmarks/{bid}.json"}],
    }
    return {
        "index.json": index,
        f"benchmarks/{bid}.json": full,
        "models.json": {"schema": SCHEMA, "generated_at": generated, "benchmark": bid, "models": rows},
        "pareto.json": pareto_doc,
        "recommend.json": recommend,
    }


def bbeh_pairs(bench):
    return {"comparison": bench.get("comparison", {})}


def bbeh_pairs_doc(bench, generated):
    return {
        "schema": SCHEMA,
        "generated_at": generated,
        "benchmark": bench["id"],
        "test": "Paired cell comparison on the 20-task screen: counts of configurations where one model version solves more, the other solves more, or they tie. Not a significance test.",
        "comparison": bench.get("comparison", {}),
    }


def bbeh_table(cid, caption, cols, rows):
    head = "".join(
        f'<th scope="col" class="{t}" title="{esc(tip)}"><button type="button" class="sort" data-type="{t}">{esc(name)}</button></th>'
        for name, t, tip, _, _ in cols
    )
    body = []
    for r in rows:
        cells = []
        for i, (name, t, tip, vfn, hfn) in enumerate(cols):
            tag = "th" if i == 0 else "td"
            scope = ' scope="row"' if i == 0 else ""
            cells.append(f'<{tag}{scope} class="{t}" data-v="{esc(vfn(r))}">{hfn(r)}</{tag}>')
        body.append(f'<tr>{"".join(cells)}</tr>')
    return (
        f'<div class="table-wrap"><table class="results" data-arm="{esc(cid)}">'
        f'<caption class="sr-only">{esc(caption)}</caption>'
        f'<thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'
    )


def bbeh_scatter(cid, title, rows, x="cost_per_1k_tasks_usd", y="accuracy"):
    pts = [r for r in rows if r.get(x) and r.get(y) is not None]
    if len(pts) < 2:
        return ""
    W, H = 760, 340
    ml, mr, mt, mb = 58, 24, 20, 48
    pw, ph = W - ml - mr, H - mt - mb
    xs = [max(r[x], 1e-6) for r in pts]
    ys = [r[y] for r in pts]
    lxlo, lxhi = math.log10(min(xs)), math.log10(max(xs))
    pad = (lxhi - lxlo) * 0.08 or 0.2
    lxlo, lxhi = lxlo - pad, lxhi + pad
    ylo, yhi = max(0.0, min(ys) - 0.05), min(1.0, max(ys) + 0.05)
    if yhi <= ylo:
        yhi = ylo + 0.1

    def X(v):
        return ml + (math.log10(max(v, 1e-6)) - lxlo) / (lxhi - lxlo) * pw

    def Y(v):
        return mt + ph - (v - ylo) / (yhi - ylo) * ph

    out = svg_open(cid, W, H, title)
    for i in range(5):
        val = ylo + (yhi - ylo) * i / 4
        yy = Y(val)
        out.append(f'<line class="grid" x1="{ml}" y1="{yy:.1f}" x2="{ml + pw}" y2="{yy:.1f}"/>')
        out.append(f'<text class="tick" x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end">{val:.2f}</text>')
    for e in range(math.floor(lxlo), math.ceil(lxhi) + 1):
        for m in (1, 2, 5):
            v = m * 10 ** e
            if min(xs) * 0.99 <= v <= max(xs) * 1.01:
                xx = X(v)
                out.append(f'<line class="grid" x1="{xx:.1f}" y1="{mt}" x2="{xx:.1f}" y2="{mt + ph}"/>')
                out.append(f'<text class="tick" x="{xx:.1f}" y="{mt + ph + 18}" text-anchor="middle">{fmt_k(v)}</text>')
    out.append(f'<line class="axis" x1="{ml}" y1="{mt + ph}" x2="{ml + pw}" y2="{mt + ph}"/>')
    out.append(f'<line class="axis" x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt + ph}"/>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 10}" text-anchor="middle">Estimated cost per 1,000 tasks, USD (log scale)</text>')
    out.append(f'<text class="axis-label" x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">Accuracy</text>')
    front = sorted((r for r in pts if r.get("pareto")), key=lambda r: r[x])
    if len(front) > 1:
        path = " ".join(f"{X(r[x]):.1f},{Y(r[y]):.1f}" for r in front)
        out.append(f'<polyline class="frontier" points="{path}"/>')
    mini = [{"id": r["name"], "name": r["name"], "row": r} for r in pts]
    for m in mini:
        r = m["row"]
        cx, cy = X(r[x]), Y(r[y])
        cls = "pt pt-front" if r.get("pareto") else "pt pt-dom"
        out.append(f'<circle class="{cls}" cx="{cx:.1f}" cy="{cy:.1f}" r="5"/>')
        tip = tip_attr(r["name"], [
            ["Accuracy", f'{r["accuracy"] * 100:.0f}% ({r["correct"]}/{r["n"]})'],
            ["Estimated cost", fmt_usd(r["usd"])],
            ["Per 1k tasks", fmt_k(r[x])],
            ["Truncated", str(r.get("truncated", "-"))],
        ])
        label = f'{r["name"]}: {r["accuracy"] * 100:.0f}%'
        out.append(f'<circle class="hit" cx="{cx:.1f}" cy="{cy:.1f}" r="13" tabindex="0" role="img" aria-label="{esc(label)}" {tip}/>')
    out.extend(place_labels(mini, lambda m: (X(m["row"][x]), Y(m["row"][y])), lambda m: bool(m["row"].get("pareto")), (ml, mt, ml + pw, mt + ph)))
    out.append("</svg>")
    return "".join(out)


def bbeh_rows_table(cid, caption, rows, tasks):
    cols = [
        ("Config (width:depth:generator effort:judge effort)", "text", "Width:depth:generator effort:judge effort", lambda r: r["name"].lower(),
         lambda r: f'<span class="model"><span class="mname">{esc(r["name"])}</span></span>'
                   + ('<div class="tags"><span class="tag tag-front" title="On the cost-accuracy Pareto frontier">Pareto</span></div>' if r.get("pareto") else "")),
        ("Accuracy", "num", "Correct answers / tasks", lambda r: f'{r["accuracy"]:.4f}',
         lambda r: f'{fmt_pct(r["accuracy"])}{bar(r["accuracy"])}'),
        ("Correct", "num", "Correct answers / tasks", lambda r: str(r["correct"]),
         lambda r: f'{r["correct"]}<span class="of">/{r["n"]}</span>'),
        ("Cost", "num", "Estimated cost for this stage", lambda r: f'{r["usd"]:.6f}', lambda r: esc(fmt_usd(r["usd"]))),
        ("$ / 1k tasks", "num", "Estimated cost per 1,000 tasks", lambda r: f'{r["cost_per_1k_tasks_usd"]:.2f}', lambda r: fmt_k(r["cost_per_1k_tasks_usd"])),
        ("Truncated", "num", "Generations cut by the output cap", lambda r: str(r.get("truncated", 0)), lambda r: str(r.get("truncated", 0))),
        ("Median", "num", "Median wall time per call, milliseconds", lambda r: f'{r.get("ms") or 0:.0f}', lambda r: f'{r.get("ms") or 0:.0f} ms'),
        ("Reasoning tok", "num", "Reported reasoning tokens", lambda r: str(r.get("reasoning", 0)), lambda r: f'{r.get("reasoning", 0):,}'),
    ]
    return bbeh_table(cid, caption, cols, rows)


def bbeh_search_table(cid, rows):
    cols = [
        ("Arm", "text", "Search strategy", lambda r: r["name"],
         lambda r: f'<span class="model"><span class="mname">{esc(r["name"])}</span><span class="vendor">{esc(r["label"])}</span></span>'
                   + ('<div class="tags"><span class="tag tag-front" title="On the cost-accuracy Pareto frontier">Pareto</span></div>' if r.get("pareto") else "")),
        ("Accuracy", "num", "Correct answers / 100 tasks", lambda r: f'{r["accuracy"]:.4f}',
         lambda r: f'{fmt_pct(r["accuracy"])}{bar(r["accuracy"])}'),
        ("Correct", "num", "Correct answers / tasks", lambda r: str(r["correct"]), lambda r: f'{r["correct"]}<span class="of">/{r["n"]}</span>'),
        ("Cost", "num", "Estimated cost for 100 tasks", lambda r: f'{r["usd"]:.6f}', lambda r: esc(fmt_usd(r["usd"]))),
        ("$ / 1k tasks", "num", "Estimated cost per 1,000 tasks", lambda r: f'{r["cost_per_1k_tasks_usd"]:.2f}', lambda r: fmt_k(r["cost_per_1k_tasks_usd"])),
        ("Truncated", "num", "Generations cut by the output cap", lambda r: str(r.get("truncated", 0)), lambda r: str(r.get("truncated", 0))),
        ("Median", "num", "Median wall time, milliseconds", lambda r: f'{r.get("p50_ms") or 0:.0f}', lambda r: f'{r.get("p50_ms") or 0:.0f} ms'),
        ("Wins/losses", "num", "Tasks this arm solves that baseline does not, and vice versa", lambda r: str(r.get("wins", 0)),
         lambda r: f'{r.get("wins", 0)} / {r.get("losses", 0)}'),
        ("Pruned correct", "num", "Correct drafts dropped by pruning / rounds that had a correct draft", lambda r: str(r.get("correct_drafts_dropped", 0)),
         lambda r: f'{r.get("correct_drafts_dropped", 0)} / {r.get("prunable_rounds", 0)}'),
    ]
    return bbeh_table(cid, "Search strategies on 100 BBEH Mini tasks, DeepSeek V4.1 Flash 1017", cols, rows)


def bbeh_followup_table(cid, rows):
    cols = [
        ("Config", "text", "Width:depth:generator effort:judge effort", lambda r: r["name"].lower(), lambda r: esc(r["name"])),
        ("4096", "num", "Correct on 20 tasks with the 4096 output cap", lambda r: f'{r["old_accuracy"]:.4f}', lambda r: f'{r["old_correct"]}/20'),
        ("16384", "num", "Correct on 20 tasks with the 16384 output cap", lambda r: f'{r["accuracy"]:.4f}', lambda r: f'{r["correct"]}/20'),
        ("Delta", "num", "Change in correct answers", lambda r: str(r["delta_correct"]), lambda r: f'{r["delta_correct"]:+d}'),
        ("Truncated", "num", "Truncations at 4096 -> 16384", lambda r: f'{r["old_truncated"]}', lambda r: f'{r["old_truncated"]} &rarr; {r["truncated"]}'),
        ("Cost 4096", "num", "Estimated cost at 4096", lambda r: f'{r["old_usd"]:.6f}', lambda r: esc(fmt_usd(r["old_usd"]))),
        ("Cost 16384", "num", "Estimated cost at 16384", lambda r: f'{r["usd"]:.6f}', lambda r: esc(fmt_usd(r["usd"]))),
        ("Reasoning tok", "num", "Reported reasoning tokens at 16384", lambda r: str(r.get("reasoning", 0)), lambda r: f'{r.get("reasoning", 0):,}'),
    ]
    return bbeh_table(cid, "Output-cap follow-up on the 20-task screen", cols, rows)


def bbeh_verdict(bench):
    arm_a = next((x for x in bench["arms"] if x["id"] == "1017"), bench["arms"][0])
    arm_b = next((x for x in bench["arms"] if x["id"] == "1214"), bench["arms"][-1])
    a_id, b_id = arm_a["id"], arm_b["id"]

    def by_name(arm, stage):
        return {r["name"]: r for r in arm.get(stage, [])}

    sa, sb = by_name(arm_a, "screen"), by_name(arm_b, "screen")
    names = sorted(set(sa) & set(sb))
    a_correct = sum(sa[n]["correct"] for n in names)
    b_correct = sum(sb[n]["correct"] for n in names)
    a_usd = sum(sa[n]["usd"] for n in names)
    b_usd = sum(sb[n]["usd"] for n in names)
    a_trunc = sum(sa[n].get("truncated") or 0 for n in names)
    b_trunc = sum(sb[n].get("truncated") or 0 for n in names)
    a_out = sum(sa[n].get("output") or 0 for n in names)
    b_out = sum(sb[n].get("output") or 0 for n in names)
    a_reason = sum(sa[n].get("reasoning") or 0 for n in names)
    b_reason = sum(sb[n].get("reasoning") or 0 for n in names)
    a_wins = sum(1 for n in names if sa[n]["correct"] > sb[n]["correct"])
    b_wins = sum(1 for n in names if sb[n]["correct"] > sa[n]["correct"])
    ties = len(names) - a_wins - b_wins

    groups = {}
    for n in names:
        parts = n.split(":")
        key = f"{parts[2]}/{parts[3]}" if len(parts) == 4 else "other"
        g = groups.setdefault(key, {"cells": 0, "b_wins": 0, "a_wins": 0, "ties": 0, "a_correct": 0, "b_correct": 0, "a_usd": 0.0, "b_usd": 0.0})
        x, y = sa[n], sb[n]
        g["cells"] += 1
        g["a_correct"] += x["correct"]
        g["b_correct"] += y["correct"]
        g["a_usd"] += x["usd"]
        g["b_usd"] += y["usd"]
        if y["correct"] > x["correct"]:
            g["b_wins"] += 1
        elif x["correct"] > y["correct"]:
            g["a_wins"] += 1
        else:
            g["ties"] += 1
    effort_rows = "".join(
        f'<tr><th scope="row"><code>{esc(k)}</code></th><td class="num">{g["cells"]}</td>'
        f'<td class="num">{g["b_wins"]}</td><td class="num">{g["a_wins"]}</td><td class="num">{g["ties"]}</td>'
        f'<td class="num">{g["b_correct"] - g["a_correct"]:+d}</td>'
        f'<td class="num">{g["b_usd"] / g["a_usd"]:.2f}&times;</td></tr>'
        for k, g in sorted(groups.items(), key=lambda kv: (-kv[1]["b_wins"], -(kv[1]["b_correct"] - kv[1]["a_correct"]), kv[0]))
    )

    picks = {arm["id"]: {k: bbeh_pick(arm, k) for k in ("best_accuracy", "best_value", "cheapest")} for arm in (arm_a, arm_b)}
    pa, pb = picks[a_id], picks[b_id]

    def pick_cell(p):
        value = p["correct"] / p["cost_usd"] if p["cost_usd"] else 0
        return (
            f'<code>{esc(p["config"])}</code> &mdash; {p["correct"]}/{p["n"]} for {esc(fmt_usd(p["cost_usd"]))} '
            f'({esc(fmt_k(p["cost_per_1k_tasks_usd"]))}/1k tasks; {value:.0f} correct/$)'
        )

    final_rows = "".join(
        f'<tr><th scope="row">{label}</th><td>{pick_cell(pa[key])}</td><td>{pick_cell(pb[key])}</td></tr>'
        for key, label in (("best_accuracy", "Best accuracy"), ("cheapest", "Cheapest finalist (lowest cost)"))
    )

    fa, fb = by_name(arm_a, "followup"), by_name(arm_b, "followup")
    fnames = sorted(set(fa) & set(fb))
    f_a_wins = sum(1 for n in fnames if fa[n]["correct"] > fb[n]["correct"])
    f_b_wins = sum(1 for n in fnames if fb[n]["correct"] > fa[n]["correct"])
    f_ties = len(fnames) - f_a_wins - f_b_wins
    f_a_cheaper = sum(1 for n in fnames if fa[n]["usd"] < fb[n]["usd"])
    f_b_cheaper = sum(1 for n in fnames if fb[n]["usd"] < fa[n]["usd"])
    f_a_usd = sum(fa[n]["usd"] for n in fnames)
    f_b_usd = sum(fb[n]["usd"] for n in fnames)

    a_win_names = sorted((n for n in fnames if fa[n]["correct"] > fb[n]["correct"]),
                         key=lambda n: (-(fa[n]["correct"] - fb[n]["correct"]), fa[n]["usd"]))[:2]
    b_win_names = sorted((n for n in fnames if fb[n]["correct"] > fa[n]["correct"]),
                         key=lambda n: (-(fb[n]["correct"] - fa[n]["correct"]), fb[n]["usd"]))[:1]
    tie_names = sorted((n for n in fnames if fa[n]["correct"] == fb[n]["correct"]),
                       key=lambda n: (-fa[n]["correct"], fa[n]["usd"]))[:1]
    example_rows = []
    for n in a_win_names + b_win_names + tie_names:
        d = fa[n]["correct"] - fb[n]["correct"]
        outcome = f"{a_id} +{d}" if d > 0 else (f"{b_id} +{-d}" if d < 0 else "Tie")
        example_rows.append(
            f'<tr><th scope="row"><code>{esc(n)}</code></th>'
            f'<td class="num">{fa[n]["correct"]}/20</td><td class="num">{fb[n]["correct"]}/20</td>'
            f'<td class="num">{esc(fmt_usd(fa[n]["usd"]))}</td><td class="num">{esc(fmt_usd(fb[n]["usd"]))}</td>'
            f'<td>{esc(outcome)}</td></tr>'
        )

    final_a, final_b = by_name(arm_a, "final"), by_name(arm_b, "final")
    best_a_cfg, best_b_cfg = pa["best_accuracy"]["config"], pb["best_accuracy"]["config"]
    best_a_trunc = final_a[best_a_cfg].get("truncated") or 0
    best_b_trunc = final_b[best_b_cfg].get("truncated") or 0
    best_a_width, best_b_width = best_a_cfg.split(":")[0], best_b_cfg.split(":")[0]
    acc_delta = pb["best_accuracy"]["correct"] - pa["best_accuracy"]["correct"]
    best_cheaper_pct = (1 - pb["best_accuracy"]["cost_usd"] / pa["best_accuracy"]["cost_usd"]) * 100

    rates_a, rates_b = arm_a["rates_usd_per_m"], arm_b["rates_usd_per_m"]
    price_rows = []
    for label, key in (("Input", "input"), ("Cached input", "cached_input"), ("Output", "output")):
        ra, rb = rates_a[key], rates_b[key]
        ratio = rb / ra if ra else 0
        price_rows.append(
            f'<tr><th scope="row">{label}</th><td class="num">${ra:g}</td><td class="num">${rb:g}</td>'
            f'<td class="num">{ratio:.2f}&times; ({(ratio - 1) * 100:+.0f}%)</td></tr>'
        )

    def change(a, b):
        if not a:
            return "-"
        pct = (b / a - 1) * 100
        return f"{pct:+.1f}%" if abs(pct) < 1 else f"{pct:+.0f}%"

    realized_rows = [
        ("Sum of 84 screen cell costs (no-cache, cumulative per config)", fmt_usd(a_usd), fmt_usd(b_usd), change(a_usd, b_usd)),
        ("Output tokens, screen", f"{a_out / 1e6:.1f}M", f"{b_out / 1e6:.1f}M", change(a_out, b_out)),
        ("Reasoning tokens, screen", f"{a_reason / 1e6:.1f}M", f"{b_reason / 1e6:.1f}M", change(a_reason, b_reason)),
        ("Truncated generations, screen", f"{a_trunc:,}", f"{b_trunc:,}", change(a_trunc, b_trunc)),
        ("All calls, full campaign (cached input)", fmt_usd(arm_a["spend_usd"]), fmt_usd(arm_b["spend_usd"]), change(arm_a["spend_usd"], arm_b["spend_usd"])),
    ]
    if arm_a.get("spend_nocache_usd") is not None and arm_b.get("spend_nocache_usd") is not None:
        realized_rows.append(
            ("All calls, full campaign (no-cache rates)", fmt_usd(arm_a["spend_nocache_usd"]), fmt_usd(arm_b["spend_nocache_usd"]),
             change(arm_a["spend_nocache_usd"], arm_b["spend_nocache_usd"]))
        )
    realized_html = "".join(
        f'<tr><th scope="row">{label}</th><td class="num">{a}</td><td class="num">{b}</td><td class="num">{c}</td></tr>'
        for label, a, b, c in realized_rows
    )

    return f"""
  <section class="wrap block" id="compare" aria-labelledby="compare-h">
    <div class="section-head">
      <h2 id="compare-h">Is DeepSeek V4.1 Flash 1214 better than DeepSeek V4.1 Flash 1017, and how do their prices compare?</h2>
      
    </div>
    <p class="lead">Answer: DeepSeek V4.1 Flash 1214 solves more tasks than DeepSeek V4.1 Flash 1017 when reasoning effort is on and the output cap is 4096 tokens. A cell is one configuration run on the same 20 tasks by both versions. The screen is the first step of the experiment: all 84 configurations run on those 20 tasks. 1214 has more correct answers in {b_wins} of the {len(names)} matched cells. 1017 has more correct answers in {a_wins} cells. The versions tie in {ties} cells. A finalist is a configuration that reached the last step and was re-run on all 100 tasks. The best 1214 finalist solves {pb["best_accuracy"]["correct"]}/100 correct answers for {esc(fmt_usd(pb["best_accuracy"]["cost_usd"]))}. The best 1017 finalist solves {pa["best_accuracy"]["correct"]}/100 correct answers for {esc(fmt_usd(pa["best_accuracy"]["cost_usd"]))}. In the follow-up with a 16384-token output cap, 1017 has more correct answers in {f_a_wins} of {len(fnames)} matched cells. The cheapest 1017 finalist costs {(1 - pa["cheapest"]["cost_usd"] / pb["cheapest"]["cost_usd"]) * 100:.0f}% less than the cheapest 1214 finalist and solves one fewer task correctly. Prices: the 1214 input rate is {(1 - rates_b["input"] / rates_a["input"]) * 100:.0f}% lower than the 1017 input rate. The 1214 output rate is {(rates_b["output"] / rates_a["output"] - 1) * 100:.0f}% higher than the 1017 output rate. The 1214 cached input rate is {rates_b["cached_input"] / rates_a["cached_input"]:.1f}&times; the 1017 cached input rate. The same 84-configuration screen costs {b_usd / a_usd:.2f}&times; more for 1214 ({esc(fmt_usd(b_usd))} vs {esc(fmt_usd(a_usd))}).</p>
    <dl class="stats">
      <div><dt>Screen cells where 1214 has more correct answers</dt><dd>{b_wins} of {len(names)}</dd></div>
      <div><dt>Screen cells where 1017 has more correct answers</dt><dd>{a_wins} of {len(names)}</dd></div>
      <div><dt>Screen cells where the versions tie</dt><dd>{ties} of {len(names)}</dd></div>
      <div><dt>Best finalist correct answers: 1214 vs 1017</dt><dd>{pb["best_accuracy"]["correct"]} vs {pa["best_accuracy"]["correct"]}</dd></div>
      <div><dt>Screen cost: 1214 divided by 1017</dt><dd>{b_usd / a_usd:.2f}&times;</dd></div>
      <div><dt>16384-token follow-up cells where 1017 has more correct answers</dt><dd>{f_a_wins} of {len(fnames)}</dd></div>
    </dl>

    <h3 class="sub-h">1214 wins on the 84-configuration screen (20 tasks per cell)</h3>
    <div class="table-wrap"><table class="mini">
      <thead><tr><th scope="col">Generator / judge effort</th><th scope="col" class="num">Cells</th><th scope="col" class="num">1214 wins</th><th scope="col" class="num">1017 wins</th><th scope="col" class="num">Ties</th><th scope="col" class="num">&Delta; correct</th><th scope="col" class="num">1214/1017 cost</th></tr></thead>
      <tbody>{effort_rows}</tbody>
    </table></div>
    <p class="fine">A cell is one configuration run on the same 20 tasks for both model versions. A win means more correct answers in that cell. Across the {len(names)} matched cells, 1214 has {b_correct} correct answers and 1017 has {a_correct} correct answers (+{(b_correct / a_correct - 1) * 100:.1f}%). 1214 has {b_trunc:,} truncated generations (answers stopped by the 4096-token output cap) and 1017 has {a_trunc:,} truncated generations ({change(a_trunc, b_trunc)}). 1214 costs {esc(fmt_usd(b_usd))} and 1017 costs {esc(fmt_usd(a_usd))} for these cells ({b_usd / a_usd:.2f}&times;). 1214 has more correct answers at higher effort levels. The <code>off/off</code> effort pair is nearly tied. Two effort pairs have slightly more correct answers for 1017. Paired counts on 20 tasks are noisy. They are not a significance test.</p>

    <h3 class="sub-h">On 100-task finalists</h3>
    <div class="table-wrap"><table class="mini">
      <thead><tr><th scope="col">Pick</th><th scope="col">DeepSeek V4.1 Flash 1017</th><th scope="col">DeepSeek V4.1 Flash 1214</th></tr></thead>
      <tbody>{final_rows}</tbody>
    </table></div>
    <p class="fine">1214's best finalist has {acc_delta} more correct answers than 1017's best finalist. It costs {best_cheaper_pct:.0f}% less. It also has higher accuracy per dollar: {pb["best_accuracy"]["correct"] / pb["best_accuracy"]["cost_usd"]:.0f} correct per dollar for 1214 and {pa["best_accuracy"]["correct"] / pa["best_accuracy"]["cost_usd"]:.0f} correct per dollar for 1017. The cheapest finalist is configuration <code>1:1:off:off</code> in both versions. This code means width 1, depth 1, generator effort off and judge effort off. The four fields are width, depth, generator effort and judge effort, in this order. Width is the number of candidate solutions in the run. Effort off means that no extra reasoning effort was requested. 1214 gets one more correct answer with this configuration and costs {pb["cheapest"]["cost_usd"] / pa["cheapest"]["cost_usd"]:.2f}&times; more. 1214's best finalist uses width {best_b_width} and truncates {best_b_trunc} generations. 1017's best finalist uses width {best_a_width} and truncates {best_a_trunc} generations.</p>

    <h3 class="sub-h">At a 16384 output cap, 1017 wins</h3>
    <p class="fine">The follow-up reruns the 12 configurations that truncated most at the 4096 output cap. It uses the same 20 screen tasks and a 16384 output cap. 1017 wins {f_a_wins} cells, 1214 wins {f_b_wins} cells, and {f_ties} cells tie. 1017 is cheaper in {f_a_cheaper} of {len(fnames)} cells. The totals are {esc(fmt_usd(f_a_usd))} for 1017 and {esc(fmt_usd(f_b_usd))} for 1214. This is a 20-task follow-up that checks sensitivity to the output cap. It is not a full re-run.</p>
    <div class="table-wrap"><table class="mini">
      <thead><tr><th scope="col">Config</th><th scope="col" class="num">1017</th><th scope="col" class="num">1214</th><th scope="col" class="num">1017 cost</th><th scope="col" class="num">1214 cost</th><th scope="col">Outcome</th></tr></thead>
      <tbody>{"".join(example_rows)}</tbody>
    </table></div>

    <h3 class="sub-h">Prices and token usage</h3>
    <div class="table-wrap"><table class="mini">
      <thead><tr><th scope="col">Pinned rate per 1M tokens</th><th scope="col" class="num">1017</th><th scope="col" class="num">1214</th><th scope="col" class="num">1214 vs 1017</th></tr></thead>
      <tbody>{"".join(price_rows)}</tbody>
    </table></div>
    <div class="table-wrap"><table class="mini" style="margin-top:12px">
      <thead><tr><th scope="col">Measured cost and tokens</th><th scope="col" class="num">1017</th><th scope="col" class="num">1214</th><th scope="col" class="num">1214 vs 1017</th></tr></thead>
      <tbody>{realized_html}</tbody>
    </table></div>
    <p class="fine">Output tokens are the largest token group. 1214's output rate is 73% higher than 1017's output rate. 1214's input rate is 31% lower than 1017's input rate. The higher output rate has the larger effect because output tokens dominate the count. Cached input costs 10.4&times; more per token for 1214 than for 1017. The higher total bill does not mean a higher cost per solved task. 1214's best finalist is cheaper because it uses width 4 instead of width 8 and truncates fewer generations. Screen cell costs use no-cache rates accumulated per configuration. Shared calls therefore appear in every configuration that used them. Full-campaign totals come from the call journals. They count each API call once across the effort grid, the 16k follow-up and, for 1017, the 100-task search run. The cached-input total prices cache reads at the cached-input rate. The no-cache total prices all input tokens at the input rate. All figures are estimates from pinned rates. They are not provider-billed receipts.</p>
  </section>"""


def bbeh_page(ctx, bench, payload, pairs, archive_name, og):
    bid = bench["id"]
    base = ctx["base"]
    stats = bench_stats(bench)
    arms = bench["arms"]
    api_base = API
    bench_api = f"{api_base}/benchmarks/{bid}"
    archive_url = f"/archive/{archive_name}"
    scope = bench.get("comparability", "")
    verdict_block = bbeh_verdict(bench)

    search_arm = next((a for a in arms if a.get("search100")), None)
    search_block = ""
    if search_arm:
        search_block = f"""
  <section class="wrap block" id="search" aria-labelledby="search-h">
    <div class="section-head">
      <h2 id="search-h">Search strategies on 100 tasks</h2>
      <p class="caveat">{esc(search_arm["name"])}, one sample per task. A single extended answer is the baseline with the highest accuracy. Wider search and tree pruning add calls and do not improve accuracy.</p>
    </div>
    <figure class="chart">
      <figcaption>
        <span class="chart-title">Accuracy vs estimated cost, 100 tasks</span>
        <span class="legend"><svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line"/><circle cx="11" cy="5" r="4" class="key-front"/></svg>Pareto frontier <svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Dominated</span>
      </figcaption>
      {bbeh_scatter(f"search-{bid}", "Accuracy vs estimated cost on 100 BBEH Mini tasks", search_arm["search100"])}
    </figure>
    {bbeh_search_table(f"search-table-{bid}", search_arm["search100"])}
    <p class="fine">Baseline: one answer with a 1024-token output cap. <code>long</code>: one answer with a 4096-token output cap; the prompt asks for a checked solution. <code>sc4</code>: majority vote over four independent answers. <code>flat4/8</code>: flat answer search with full-text consensus. <code>tree2/3</code>: beam search that prunes drafts. "Pruned correct" counts correct drafts dropped by pruning and rounds that had at least one correct draft.</p>
  </section>"""

    tabs, panels = [], []
    for i, a in enumerate(arms):
        sel = "true" if i == 0 else "false"
        tabs.append(
            f'<button type="button" role="tab" id="tab-{esc(a["id"])}" aria-controls="run-{esc(a["id"])}" '
            f'aria-selected="{sel}" data-run="{esc(a["id"])}">{esc(a["label"])}<span class="tab-n">{len(a["screen"])} configs</span></button>'
        )
        rates = a["rates_usd_per_m"]
        meta = [
            f'{a["endpoint"]}',
            f'{a["calls"]:,} calls',
            f'{esc(fmt_usd(a["spend_usd"]))} estimated, all stages (cached input)',
            f'{len(a["screen"])} screen configs on 20 tasks',
            f'{len(a["final"])} finalists on 100 tasks',
            f'rates ${rates["input"]:g} in / ${rates["cached_input"]:g} cached / ${rates["output"]:g} out per 1M',
        ]
        panels.append(f"""
<section class="run" role="tabpanel" id="run-{esc(a["id"])}" aria-labelledby="tab-{esc(a["id"])}" data-run="{esc(a["id"])}">
  <p class="run-blurb">{esc(a["name"])}: {len(a["screen"])} configurations screened on 20 tasks, then {len(a["final"])} finalists re-run on the remaining 80 and reported on all 100.</p>
  <ul class="run-meta">{"".join(f"<li>{x}</li>" for x in meta)}</ul>
  <figure class="chart">
    <figcaption>
      <span class="chart-title">Finalists: accuracy vs estimated cost, 100 tasks</span>
      <span class="legend"><svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line"/><circle cx="11" cy="5" r="4" class="key-front"/></svg>Pareto frontier <svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Dominated</span>
    </figcaption>
    {bbeh_scatter(f"final-{bid}-{a['id']}", f'{a["name"]}: finalists on 100 BBEH Mini tasks', a["final"])}
  </figure>
  {bbeh_rows_table(f"final-{bid}-{a['id']}", f'{a["name"]}: finalists on 100 tasks', a["final"], 100)}
  <details class="baselines">
    <summary>84-configuration screen (20 tasks) and 16k output-cap follow-up</summary>
    <h3 class="sub-h">Screen: 84 configurations on 20 tasks</h3>
    {bbeh_rows_table(f"screen-{bid}-{a['id']}", f'{a["name"]}: 84-configuration screen on 20 tasks', a["screen"], 20)}
    <h3 class="sub-h">Follow-up: {len(a["followup"])} configurations at a 16384 output cap</h3>
    {bbeh_followup_table(f"followup-{bid}-{a['id']}", a["followup"])}
    <p class="fine">The screen selects the highest-accuracy configuration in each family (single path, symmetric search, stronger judge, stronger generator) on the first 20 tasks. It then reruns those finalists on the other 80 tasks. With 20 tasks, a one-task difference is noise.</p>
  </details>
</section>""")

    defs = f"""
  <section class="method wrap" id="method" aria-labelledby="method-h">
    <h2 id="method-h">Method</h2>
    <dl class="defs">
      <div><dt>Dataset</dt><dd>{esc(bench["corpus"]["dataset"])}, 100 tasks: 20 each from zebra puzzles, web of lies, boardgame QA, spatial reasoning and time arithmetic. Revision <code>{esc(bench["corpus"]["revision"][:12])}</code>. This is a 100-task subset. It is not the full BBEH leaderboard.</dd></div>
      <div><dt>Scoring</dt><dd>The official BBEH <code>evaluate_correctness</code> scorer runs locally and checks each final answer against the known correct answer. Gold labels are never sent to the model. No LLM judge scores the final answers.</dd></div>
      <div><dt>Configurations</dt><dd>Each configuration is written as width:depth:generator effort:judge effort. For example, <code>8:1:off:off</code> means width 8, depth 1, generator effort off and judge effort off. Width is the number of candidate solutions in the run. Width 1 revises its own solution. Wider runs rank complete solutions, keep the top half and extend or challenge each one. The generator is the model version that produces candidate answers. DeepSeek V4.1 Flash 1017 and DeepSeek V4.1 Flash 1214 are the generator versions in this benchmark. In wider runs, judge calls are separate model calls. The judge calls rank the complete candidate answers. They decide which candidate answers continue to the next depth step. Judge effort is the reasoning effort requested for those ranking calls. The judge does not score final answers. Depth values in this benchmark are 1, 2 or 3. Effort is the requested reasoning effort: off, low, high or max. The generator effort and the judge effort can differ. The screen covers 84 configurations on 20 tasks. Four finalists per model version are re-run on the other 80 tasks and reported on all 100 tasks.</dd></div>
      <div><dt>Follow-up</dt><dd>The 12 configurations that truncated most at the 4096 output cap are re-run on the same 20 tasks with a 16384 cap.</dd></div>
      <div><dt>Cost</dt><dd>{esc(bench.get("cost_source", ""))} DeepSeek V4.1 Flash 1017 rates: $0.026 input, $0.0013 cached input, $0.26 output per 1M tokens on {esc(arms[0]["endpoint"])}. DeepSeek V4.1 Flash 1214 rates: $0.018 input, $0.0135 cached input, $0.45 output per 1M tokens on {esc(arms[1]["endpoint"])}. These costs are estimates. They are not provider-billed receipts.</dd></div>
      <div><dt>Limits</dt><dd>Two DeepSeek V4.1 Flash versions (1017 and 1214), one sample per configuration, 100 tasks total. Effort is a requested parameter. Reasoning-token telemetry shows that reasoning tokens are consumed. It does not show that every effort level maps to a distinct internal mode.</dd></div>
      <div><dt>What is not published</dt><dd>Task texts, gold answers and model outputs stay private.</dd></div>
    </dl>
  </section>"""

    api_rows = [
        endpoint_row(f"{bench_api}.json", f"GET /api/v1/benchmarks/{bid}.json", "Everything: corpus, caveats, search comparison, 84-config screen, finalists, follow-up"),
        endpoint_row(archive_url, f"GET /archive/{archive_name}", "The same data, frozen at publication: cite this file, it never changes"),
        endpoint_row(f"{bench_api}/models.json", f"GET /api/v1/benchmarks/{bid}/models.json", "One flat row per model version, configuration and stage"),
        endpoint_row(f"{bench_api}/models.csv", f"GET /api/v1/benchmarks/{bid}/models.csv", "The same rows as CSV"),
        endpoint_row(f"{bench_api}/pareto.json", f"GET /api/v1/benchmarks/{bid}/pareto.json", "Accuracy-cost Pareto frontier per model version over the 100-task finalists"),
        endpoint_row(f"{bench_api}/recommend.json", f"GET /api/v1/benchmarks/{bid}/recommend.json", "Best accuracy, best value and cheapest finalist per model version"),
        endpoint_row(f"{bench_api}/pairs.json", f"GET /api/v1/benchmarks/{bid}/pairs.json", "Matched-cell comparison of 1017 vs 1214 on the 20-task screen"),
        endpoint_row(f"{api_base}/index.json", "GET /api/v1/index.json", "All benchmarks and endpoints"),
    ]

    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/benchmarks/">Benchmarks</a> / {esc(bench["title"])}</p>
  <p class="eyebrow">Benchmark of {esc(bench["date"])}</p>
  <h1>{esc(bench["title"])}</h1>
  <p class="lead">{esc(bench["summary"]).replace("BBEH Mini", '<a href="' + esc(bench["corpus"]["dataset_url"]) + '" rel="noopener">BBEH Mini</a>', 1)} BBEH (BIG-Bench Extra Hard) Mini is a public set of 100 hard reasoning tasks with known correct answers, published by Google DeepMind.</p>
  <dl class="stats">
    <div><dt>Models</dt><dd>{stats["models"]}</dd></div>
    <div><dt>Tasks</dt><dd>{stats["tasks"]}</dd></div>
    <div><dt>Configurations</dt><dd>{stats["configs"]}</dd></div>
    <div><dt>Estimated cost</dt><dd>{esc(fmt_usd(stats["spend"]))}</dd></div>
  </dl>
  <ul class="proof">
    <li><a href="#method"><b>Official scorer.</b> The official BBEH scorer checks each final answer against the known correct answer. No LLM judge scores the final answers.</a></li>
    <li><a href="#search"><b>Effort and search measured.</b> 84 configurations of width, depth and reasoning effort.</a></li>
    <li><a href="#method"><b>Estimated cost.</b> Costs use pinned per-token rates. They are not provider-billed receipts.</a></li>
    <li><a href="#method"><b>Limits stated.</b> Two model versions, one 100-task subset, one sample per configuration.</a></li>
  </ul>
  <nav class="bench-nav" aria-label="Benchmark sections">
    <a href="#compare">1214 vs 1017</a>
    <a href="#search">Search</a>
    <a href="#results">Results</a>
    <a href="#method">Method</a>
    <a href="#api">API</a>
    <a href="/benchmarks/">All benchmarks</a>
  </nav>
</section>
{verdict_block}
{search_block}
  <section class="results wrap" id="results" aria-labelledby="results-h">
    <div class="section-head">
      <h2 id="results-h">Results by model version</h2>
      <p class="caveat">{esc(scope)}</p>
    <p class="fine">Config codes in the tables are written as width:depth:generator effort:judge effort. For example, <code>8:1:off:off</code> in a table means width 8, depth 1, generator effort off and judge effort off.</p>
    </div>
    <div class="tabs" role="tablist" aria-label="Model versions">{"".join(tabs)}</div>
    {"".join(panels)}
  </section>
{defs}
  <section class="api wrap" id="api" aria-labelledby="api-h">
    <h2 id="api-h">Machine-readable API for this benchmark</h2>
    <p>Static JSON, CORS open, no key. These endpoints contain only this benchmark; the <a href="/data/">site API</a> lists cross-benchmark indexes, roles and the client.</p>
    <div class="endpoints">{"".join(api_rows)}</div>
    <p class="fine">{esc(bench.get("cost_source", ""))}</p>
  </section>"""

    files = [
        (f"{API}/benchmarks/{bid}.json", "application/json"),
        (f"{API}/benchmarks/{bid}/models.csv", "text/csv"),
        (archive_url, "application/json"),
    ]
    best_final = max((x for a in arms for x in a["final"]), key=lambda x: (x["correct"], -x["usd"]))
    bbeh_desc = (
        f'How reasoning effort and search change DeepSeek V4.1 Flash accuracy: {stats["configs"]} configurations, best result '
        f'{best_final["correct"]}/100 at an estimated {fmt_usd(best_final["usd"])}.'
    )
    ds = dataset_ld(
        ctx, f'{bench["title"]} ({bid})',
        f'{bench["summary"]} {stats["models"]} model versions, {stats["configs"]} configurations, {stats["calls"]:,} calls. '
        "The official BBEH evaluator checks each answer locally. Costs are pinned-rate estimates; they are not provider-billed receipts.",
        f"/benchmarks/{bid}/", bench.get("version") or bench["date"], files,
        ["accuracy", "correct answers", "estimated cost per 1,000 tasks", "reasoning tokens", "truncated generations", "search pruning loss"],
        ["LLM benchmark", "reasoning effort", "test-time search", "BBEH", "DeepSeek", "cost per task"],
        "Each configuration answers BBEH Mini tasks. The official BBEH evaluate_correctness scorer checks answers locally. Reasoning tokens and costs are recorded for each configuration.",
    )
    write_page(ctx, f"/benchmarks/{bid}/", f'{bench["title"]}: accuracy, effort and cost', bbeh_desc, body, og, crumbs=[(bench["title"], f"/benchmarks/{bid}/")], jsonld=[ds], lastmod=bench_day(bench))


def bench_stats(bench):
    if is_bbeh(bench):
        arms = bench["arms"]
        return {
            "kind": "bbeh",
            "models": len(arms),
            "runs": len(arms),
            "calls": sum(a.get("calls") or 0 for a in arms),
            "spend": bench.get("spend_usd") or sum(a.get("spend_usd") or 0 for a in arms),
            "tasks": bench.get("corpus", {}).get("tasks"),
            "configs": max((len(a.get("screen", [])) for a in arms), default=0),
        }
    arms = bench["arms"]
    models = len({m["name"] for a in arms for m in a["models"]})
    calls = sum(a["model_calls"] for a in arms)
    return {
        "kind": "secfix",
        "models": models,
        "calls": calls,
        "runs": len(arms),
        "cases": bench.get("corpus", {}).get("cases"),
        "classes": bench.get("corpus", {}).get("classes"),
        "spend": bench.get("spend_usd") or 0,
    }


def endpoint_row(href, code, description):
    tag, link = ("div", "") if "{" in href else ("a", f' href="{esc(href)}"')
    return f'<{tag} class="endpoint"{link}><code>{esc(code)}</code><span>{description}</span></{tag}>'


def bench_page(ctx, bench, payload, pairs, archive_name, og):
    if is_bbeh(bench):
        return bbeh_page(ctx, bench, payload, pairs, archive_name, og)
    bid = bench["id"]
    base = ctx["base"]
    stats = bench_stats(bench)
    tabs, panels = render_arms(bench)
    arm0 = bench["arms"][0]
    lead = arm0["roles"].get("quality")
    edge = render_edge(bench)
    findings = render_findings(bench)
    compare = render_compare() if bid == "secfix-v2" else ""
    api_base = API
    bench_api = f"{api_base}/benchmarks/{bid}"
    archive_url = f"/archive/{archive_name}"
    scope = SCOPE if bid == "secfix-v2" else bench.get("comparability", "")

    page_title = (
        f'LLM security bug-fix benchmark: {stats["models"]} models, F1 and cost per fix'
        if bid == "secfix-v2" else f'{bench["title"]}: {stats["models"]} models, results and cost'
    )
    page_desc = f'{stats["models"]} LLMs fix security bugs, graded by a local check. {stats["calls"]:,} calls, false alarms counted.'
    if lead:
        page_desc += f' {lead["name"]} leads: F1 {fmt_f(f1(lead))}, {fmt_usd(lead["derived"]["cost_per_accepted_fix_usd"])} per fix.'

    findings_block = ""
    if findings:
        findings_block = f"""
  <section class="findings wrap" aria-labelledby="findings-h">
    <h2 id="findings-h">What the data says</h2>
    <ol class="finding-list">{findings}</ol>
  </section>"""
    edge_block = ""
    if edge:
        edge_block = f"""
  <section class="edge wrap" id="edge" aria-labelledby="edge-h">
    <div class="section-head">
      <h2 id="edge-h">What other leaderboards do not measure</h2>
      <p class="caveat">From the main run: 40 vulnerable cases and 40 already-fixed controls per model, two seeds each.</p>
    </div>
    <div class="edge-grid">{edge}</div>
    <h3 class="sub-h" id="compare">How it compares</h3>
    {compare}
    <p class="fine">Checked on the linked pages on {esc(COMPARE_CHECKED)}. "Not checked" means we could not confirm the cell value. The table compares what each benchmark measures. It does not rank benchmark quality. The other benchmarks have larger scales, real projects and open corpora. Use this benchmark together with them.</p>
  </section>"""
    defs = f"""
  <section class="method wrap" id="method" aria-labelledby="method-h">
    <h2 id="method-h">Method</h2>
    <dl class="defs">
      <div><dt>Bug-fix task</dt><dd>The model receives a file and one bug class. Positive cases contain the bug. Controls are the already-fixed version of the file. The model must state whether the file is vulnerable. If the model states that the file is vulnerable, it returns a minimal fix. A fix counts only when the local check for the case accepts it.</dd></div>
      <div><dt>Detector task</dt><dd>The model writes a detector rule for one bug class. A rule counts as generalized when it fires on held-out vulnerable files and stays silent on clean files. Firing only on the example file shown to the model does not count.</dd></div>
      <div><dt>Metrics</dt><dd>Precision = accepted fixes / bug claims. Recall = accepted fixes / cases with the bug. F1 combines precision and recall. Recall and false-alarm intervals are Wilson 95% intervals. The F1 interval is a bootstrap over resampled cases. With 10 cases, the intervals are wide. Treat small differences as noise.</dd></div>
      <div><dt>Ties</dt><dd>"Tied with #1" means the 95% bootstrap interval for the F1 difference between the model and the best model includes zero. Seeds of the same bug class are resampled as independent cases. The test can therefore separate models more easily than it should.</dd></div>
      <div><dt>Verdict only</dt><dd>This scoring rule exists for comparison with detection-only benchmarks. A claim of the right bug class on a vulnerable file counts as correct, whether or not the fix passes the local check. Precision and recall use the same formulas as the main scoring, with verdict-only hits in place of accepted fixes.</dd></div>
      <div><dt>Corpus</dt><dd>The corpus has 197 locally controlled cases in 175 bug classes. Seven bug classes span several files. Every vulnerable fixture triggers its local check. Every fixed fixture does not trigger its local check.</dd></div>
      <div><dt>Setup</dt><dd>Harness: {esc(", ".join(bench["harness"]))}. Thinking is off. All models run through {esc(bench.get("provider") or "the provider")}. Costs are provider-billed amounts. They are not list prices. Each model has a fixed budget cap in each run.</dd></div>
      <div><dt>Pareto frontier</dt><dd>A model is on the frontier when no other model in the same run is both cheaper per 1,000 tasks and has a higher F1. Only models that completed every task with F1 above zero can be on the frontier.</dd></div>
      <div><dt>What is not published</dt><dd>Case files, bug-class names and model answers are not published. Publishing them would let future models train on the test cases. It would also disclose unreported security issues.</dd></div>
    </dl>
  </section>"""
    api_rows = [
        endpoint_row(f"{bench_api}.json", f"GET /api/v1/benchmarks/{bid}.json", "Everything: counts, intervals, latency, baselines"),
        endpoint_row(archive_url, f"GET /archive/{archive_name}", "The same data, frozen at publication: cite this file, it never changes"),
        endpoint_row(f"{bench_api}/models.json", f"GET /api/v1/benchmarks/{bid}/models.json", "One flat row per run and model"),
        endpoint_row(f"{bench_api}/models.csv", f"GET /api/v1/benchmarks/{bid}/models.csv", "The same rows as CSV, with intervals, verdict-only F1, false-alarm rate, seed agreement and cost per accepted fix"),
        endpoint_row(f"{bench_api}/pareto.json", f"GET /api/v1/benchmarks/{bid}/pareto.json", "Cost-F1 Pareto frontier per run"),
        endpoint_row(f"{bench_api}/recommend.json", f"GET /api/v1/benchmarks/{bid}/recommend.json", "Picks per run and role, with the rules and presets"),
        endpoint_row(f"{bench_api}/pairs.json", f"GET /api/v1/benchmarks/{bid}/pairs.json", "Pairwise F1 tests for every pair of complete models in a run"),
        endpoint_row(f"{bench_api}/presets/omp-model-roles.yml", f"GET /api/v1/benchmarks/{bid}/presets/omp-model-roles.yml", "omp modelRoles for this benchmark, ready to merge into config.yml"),
        endpoint_row(f"{bench_api}/presets/opencode.json", f"GET /api/v1/benchmarks/{bid}/presets/opencode.json", "opencode config with model and plan agent for this benchmark"),
        endpoint_row(f"{api_base}/index.json", "GET /api/v1/index.json", "All benchmarks and endpoints"),
        endpoint_row(f"{api_base}/models/{'{id}'}.json", "GET /api/v1/models/{id}.json", "One model: every run, rank and head-to-head verdicts"),
        endpoint_row(f"{api_base}/badges/{'{id}'}.json", "GET /api/v1/badges/{id}.json", "Shields.io endpoint for a README badge; SVG at /badges/{id}.svg"),
    ]
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/benchmarks/">Benchmarks</a> / {esc(bench["title"])}</p>
  <p class="eyebrow">Benchmark of {esc(bench["date"])}</p>
  <h1>{esc(bench["title"])}</h1>
  <p class="lead">{esc(bench["summary"])}</p>
  <dl class="stats">
    <div><dt>Models</dt><dd>{stats["models"]}</dd></div>
    <div><dt>Graded calls</dt><dd>{stats["calls"]:,}</dd></div>
    <div><dt>Cases / bug classes</dt><dd>{stats["cases"]}<span class="of">/{stats["classes"]}</span></dd></div>
    <div><dt>Provider-billed</dt><dd>{esc(fmt_usd(stats["spend"]))}</dd></div>
  </dl>
  <ul class="proof">
    <li><a href="#edge-claims"><b>No LLM judge.</b> A local check accepts or rejects every fix.</a></li>
    <li><a href="#results"><b>False alarms counted.</b> Every bug case has an already-fixed control file.</a></li>
    <li><a href="#edge-cost"><b>Billed cost.</b> Costs are the amounts the provider billed. The cost per accepted fix is shown for each model.</a></li>
    <li><a href="#results"><b>Intervals shown.</b> Ranks are shown with 95% intervals. Models whose F1 is not significantly below the best model are marked "Tied with #1".</a></li>
  </ul>
  <p class="fine">Terms used on this page. F1 is a number from 0 to 1 that combines precision and recall. Precision is accepted fixes divided by bug claims. Recall is accepted fixes divided by cases that contain the bug. Higher F1 is better. A seed is a random number that changes the random choices inside a run. The same case with a different seed can receive a different answer. The main run tab is labelled Oracle because the model receives the local check for each case. The blind run tab is labelled Blind, no oracle because the model does not receive the local check. A model is on the Pareto frontier when no other model in the same run is cheaper per 1,000 tasks and has a higher F1.</p>
  <nav class="bench-nav" aria-label="Benchmark sections">
    <a href="#results">Results</a>
    <a href="#pick">Pick a model</a>
    <a href="#method">Method</a>
    <a href="#api">API</a>
    <a href="/benchmarks/">All benchmarks</a>
  </nav>
</section>
{findings_block}
{edge_block}
  <section class="results wrap" id="results" aria-labelledby="results-h">
    <div class="section-head">
      <h2 id="results-h">Results by run</h2>
      <p class="caveat">{esc(bench["comparability"])}</p>
    </div>
    <div class="tabs" role="tablist" aria-label="Runs">{tabs}</div>
    {panels}
    <p class="fine">Hover a point or a column header to see details. Click a column header to sort the table. Picks follow the rules in the <a href="#api">API</a> section.</p>
    <div class="endpoints more-links">
      <a class="endpoint" href="/models/"><code>All models</code><span>A page per model: every run, intervals, head-to-head tests and a badge</span></a>
      <a class="endpoint" href="/compare/"><code>Head to head</code><span>{sum(len(v) for v in pairs.values())} pairwise bootstrap tests of F1 differences within each run</span></a>
    </div>
  </section>
  <section class="pick wrap" id="pick" aria-labelledby="pick-h">
    <div class="section-head">
      <h2 id="pick-h">Pick a model for your budget</h2>
      <p class="caveat">Picks within one run only. Your workload may rank models differently.</p>
    </div>
    <p>Set a maximum cost per 1,000 tasks. Set the maximum share of false alarms on already-fixed code that you accept. The picker selects the model with the highest F1 that meets both limits. It then checks whether a cheaper model meets both limits and has an F1 that is not significantly lower.</p>
    {render_picker(bench, f"{API}/benchmarks/{bid}/models.json", f"{API}/benchmarks/{bid}/pairs.json")}
  </section>
  <section class="api wrap" id="api" aria-labelledby="api-h">
    <h2 id="api-h">Machine-readable API for this benchmark</h2>
    <p>Static JSON, CORS open, no key. These endpoints contain only this benchmark; the <a href="/data/">site API</a> lists cross-benchmark indexes, roles, subscriptions and the client.</p>
    <div class="endpoints">{"".join(api_rows)}</div>
    <p class="fine">{esc(scope)}</p>
  </section>
{defs}
"""
    files = [
        (f"{API}/benchmarks/{bid}.json", "application/json"),
        (f"{API}/benchmarks/{bid}/models.csv", "text/csv"),
        (archive_url, "application/json"),
    ]
    ds = dataset_ld(
        ctx, f'{bench["title"]} ({bid})',
        f'{bench["summary"]} {stats["models"]} models across {stats["runs"]} runs, {stats["calls"]:,} graded calls. '
        "A deterministic local check accepts or rejects every fix. No LLM judge is used. Costs are provider-billed.",
        f"/benchmarks/{bid}/", bench.get("version") or bench["date"], files,
        ["F1", "confirmed fixes", "false alarms on patched controls", "provider-billed cost per accepted fix", "latency", "detector rule generalization"],
        ["LLM benchmark", "security bug fixing", "vulnerability repair", "AI code review", "cost per accepted fix", "false positives"],
        "Each model gets a file and a local check for one bug class; a deterministic check accepts or rejects the fix, and already-fixed control files measure false alarms.",
    )
    write_page(ctx, f"/benchmarks/{bid}/", page_title, page_desc, body, og, crumbs=[(bench["title"], f"/benchmarks/{bid}/")], jsonld=[ds], lastmod=bench_day(bench))


def st_pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def st_frac(kn):
    return f"{kn[0]}/{kn[1]}"


def st_rate(kn):
    return kn[0] / kn[1] if kn[1] else None


ST_KEYS = {
    "solved": '<circle cx="6" cy="6" r="5" class="st-solved"/>',
    "failed": '<circle cx="6" cy="6" r="5" class="st-failed"/>',
    "hollow": '<circle cx="6" cy="6" r="4.5" class="key-a"/>',
    "ours": '<circle cx="6" cy="6" r="5" class="st-ours"/>',
    "sol": '<circle cx="6" cy="6" r="5" class="st-sol"/>',
    "dark": '<rect x="1" y="1" width="10" height="10" rx="2" class="st-col-a"/>',
    "light": '<rect x="1" y="1" width="10" height="10" rx="2" class="st-col-b"/>',
    "band": '<rect x="0" y="2" width="12" height="8" rx="2" class="st-band"/>',
    "ci": '<line x1="0" y1="6" x2="12" y2="6" class="key-ci"/>',
    "fit": '<circle cx="6" cy="6" r="4.5" class="st-fit"/>',
}


def st_legend(items):
    out = []
    for kind, label in items:
        if kind.startswith("line-"):
            n = kind[5:]
            shape = f'<line x1="0" y1="6" x2="12" y2="6" class="st-line st-line-{n}"/><circle cx="6" cy="6" r="3" class="st-dot-{n}"/>'
        else:
            shape = ST_KEYS[kind]
        out.append(f'<span class="legend-item"><svg class="key" width="12" height="12" aria-hidden="true">{shape}</svg>{esc(label)}</span>')
    return "".join(out)


def st_frame(cid, title, n, left, right, xmax, ticks, tick_fmt, axis_label):
    W, H = ROW_W, ROW_T + n * ROW_H + ROW_B
    x0, x1 = left, ROW_W - right
    X = lambda v: x0 + max(0.0, min(v, xmax)) / xmax * (x1 - x0)
    out = svg_open(cid, W, H, title, "chart-svg rows-svg")
    base = ROW_T + n * ROW_H
    for t in ticks:
        out.append(f'<line class="grid" x1="{X(t):.1f}" x2="{X(t):.1f}" y1="{ROW_T}" y2="{base}"/>')
        out.append(f'<text class="tick" x="{X(t):.1f}" y="{base + 16}" text-anchor="middle">{esc(tick_fmt(t))}</text>')
    out.append(f'<text class="axis-label" x="{(x0 + x1) / 2:.1f}" y="{H - 4}" text-anchor="middle">{esc(axis_label)}</text>')
    return out, X, x0, x1


def st_hbars(cid, title, rows, xmax, ticks, tick_fmt, axis_label, left=150, right=96):
    out, X, x0, x1 = st_frame(cid, title, len(rows), left, right, xmax, ticks, tick_fmt, axis_label)
    for i, r in enumerate(rows):
        y = row_y(i)
        out.append(f'<text class="row-label" x="{x0 - 12}" y="{y + 4:.1f}" text-anchor="end">{esc(r["name"])}</text>')
        w = X(r["value"]) - x0
        if w > 0.5:
            out.append(f'<rect class="hbar{"" if r.get("strong", True) else " hbar-dom"}" x="{x0}" y="{y - 6:.1f}" width="{w:.1f}" height="12" rx="3"/>')
        out.append(f'<line class="axis" x1="{x0}" x2="{x0}" y1="{y - 9:.1f}" y2="{y + 9:.1f}"/>')
        out.append(f'<text class="row-val" x="{max(X(r["value"]), x0) + 8:.1f}" y="{y + 4:.1f}">{esc(r["text"])}</text>')
        out.append(row_hit(i, x1, r["label"], r["name"], r["tip"]))
    out.append("</svg>")
    return "\n".join(out)


def st_dots(cid, title, rows, series, axis_label, right_heads=None, left=150, col=56):
    right = 30 + col * len(right_heads) if right_heads else 24
    ticks = [0, 0.25, 0.5, 0.75, 1.0]
    out, X, x0, x1 = st_frame(cid, title, len(rows), left, right, 1.0, ticks, lambda t: f"{t * 100:.0f}%", axis_label)
    if right_heads:
        for k, h in enumerate(right_heads):
            text, mark = (h, None) if isinstance(h, str) else h
            cx = x1 + 34 + k * col
            if mark:
                out.append(f'<circle class="{mark}" cx="{cx - len(text) * 4.3 - 9:.1f}" cy="{ROW_T - 4.5}" r="3.2"/>')
            out.append(f'<text class="col-head" x="{cx}" y="{ROW_T - 1}" text-anchor="middle">{esc(text)}</text>')
    for i, r in enumerate(rows):
        y = row_y(i)
        cls = "row-label row-label-muted" if r.get("muted") else "row-label"
        out.append(f'<text class="{cls}" x="{x0 - 12}" y="{y + 4:.1f}" text-anchor="end">{esc(r["name"])}</text>')
        vals = [r["values"].get(s["id"]) for s in series]
        vals = [v for v in vals if v is not None]
        if len(vals) > 1:
            out.append(f'<line class="db-line" x1="{X(min(vals)):.1f}" x2="{X(max(vals)):.1f}" y1="{y:.1f}" y2="{y:.1f}"/>')
        for s in series:
            ci = (r.get("ci") or {}).get(s["id"])
            if ci and ci[0] is not None:
                out.append(f'<line class="ci" x1="{X(ci[0]):.1f}" x2="{X(ci[1]):.1f}" y1="{y:.1f}" y2="{y:.1f}"/>')
                for e in ci:
                    out.append(f'<line class="ci" x1="{X(e):.1f}" x2="{X(e):.1f}" y1="{y - 5:.1f}" y2="{y + 5:.1f}"/>')
        for s in series:
            v = r["values"].get(s["id"])
            if v is not None:
                out.append(f'<circle class="{s["cls"]}" cx="{X(v):.1f}" cy="{y:.1f}" r="{s.get("r", 5.5)}"/>')
        for k, txt in enumerate(r.get("right") or []):
            strong = " row-val-strong" if k == len(r["right"]) - 1 else ""
            out.append(f'<text class="row-val{strong}" x="{x1 + 34 + k * col}" y="{y + 4:.1f}" text-anchor="middle">{esc(txt)}</text>')
        out.append(row_hit(i, x1, r.get("label") or r["name"], r["name"], r["tip"]))
    out.append("</svg>")
    return "\n".join(out)


def st_tiles(cid, title, study):
    strategies = study["strategies"]
    tasks = sorted(study["tasks"], key=lambda t: (t["source"], t["id"]))
    L, CW, RH, T, SZ, GAP = 214, 64, 26, 26, 12, 3
    W = L + CW * len(strategies) + 6
    H = T + RH * len(tasks) + 8
    out = svg_open(cid, W, H, title, "chart-svg rows-svg")
    for c, s in enumerate(strategies):
        out.append(f'<text class="col-head" x="{L + c * CW + CW / 2:.1f}" y="{T - 10}" text-anchor="middle">{esc(s["name"])}</text>')
    for i, t in enumerate(tasks):
        y = T + i * RH
        if i and t["source"] != tasks[i - 1]["source"]:
            out.append(f'<line class="axis" x1="8" x2="{W - 4}" y1="{y:.1f}" y2="{y:.1f}"/>')
        out.append(f'<text class="row-label" x="{L - 12}" y="{y + RH / 2 + 4:.1f}" text-anchor="end">{esc(t["id"])}</text>')
        for c, s in enumerate(strategies):
            cell = [a for a in study["attempts"] if a["task"] == t["id"] and a["strategy"] == s["id"]]
            cx = L + c * CW + CW / 2
            if not cell:
                out.append(f'<line class="st-none" x1="{cx - 4:.1f}" x2="{cx + 4:.1f}" y1="{y + RH / 2:.1f}" y2="{y + RH / 2:.1f}"/>')
                continue
            width = len(cell) * SZ + (len(cell) - 1) * GAP
            for k, a in enumerate(sorted(cell, key=lambda a: -a["tests_passed"] / a["tests_total"])):
                share = a["tests_passed"] / a["tests_total"]
                band = "solved" if a["solved"] else "t0" if share == 0 else "t1" if share < 0.5 else "t2" if share < 0.8 else "t3"
                x = cx - width / 2 + k * (SZ + GAP)
                yy = y + (RH - SZ) / 2
                out.append(f'<rect class="st-tile st-{band}" x="{x:.1f}" y="{yy:.1f}" width="{SZ}" height="{SZ}" rx="2.5"/>')
                if a["solved"]:
                    out.append(f'<path class="st-check" d="M{x + 3:.1f} {yy + 6.2:.1f} l2.2 2.3 l4 -4.6"/>')
                tip = [["Strategy", s["name"]], ["Tests passed", f'{a["tests_passed"]}/{a["tests_total"]}'],
                       ["Result", "solved" if a["solved"] else "failed"], ["Cost", fmt_usd(a["cost_usd"])]]
                out.append(f'<rect class="hit" x="{x - 1.5:.1f}" y="{yy - 1.5:.1f}" width="{SZ + 3}" height="{SZ + 3}" rx="3" tabindex="0" '
                           f'role="img" aria-label="{esc(t["id"])}, {esc(s["name"])}, {a["tests_passed"]} of {a["tests_total"]} tests" {tip_attr(t["id"], tip)}/>')
    out.append("</svg>")
    return "\n".join(out)


def st_tile_legend():
    keys = [("t0", "0 tests"), ("t1", "under 50%"), ("t2", "50-79%"), ("t3", "80-99%"), ("solved", "solved")]
    out = []
    for band, label in keys:
        check = '<path class="st-check" d="M3 6.2 l2.2 2.3 l4 -4.6"/>' if band == "solved" else ""
        out.append(f'<span class="legend-item"><svg class="key" width="12" height="12" aria-hidden="true"><rect x="0.5" y="0.5" width="11" height="11" rx="2.5" class="st-tile st-{band}"/>{check}</svg>{esc(label)}</span>')
    return "".join(out)


def st_scatter(cid, title, attempts, strategies):
    names = {s["id"]: s["name"] for s in strategies}
    W, H, L, R, T, B = 600, 280, 48, 16, 12, 40
    xmax = max(a["cost_usd"] for a in attempts) * 1.08
    X = lambda v: L + v / xmax * (W - L - R)
    Y = lambda v: T + (1 - v) * (H - T - B)
    out = svg_open(cid, W, H, title)
    for t in (0, 0.25, 0.5, 0.75, 1.0):
        out.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{Y(t):.1f}" y2="{Y(t):.1f}"/>')
        out.append(f'<text class="tick" x="{L - 8}" y="{Y(t) + 4:.1f}" text-anchor="end">{t * 100:.0f}%</text>')
    step = 0.25
    v = 0.0
    while v <= xmax:
        out.append(f'<line class="grid" x1="{X(v):.1f}" x2="{X(v):.1f}" y1="{T}" y2="{H - B}"/>')
        out.append(f'<text class="tick" x="{X(v):.1f}" y="{H - B + 16}" text-anchor="middle">${v:.2f}</text>')
        v += step
    out.append(f'<text class="axis-label" x="{(L + W - R) / 2:.1f}" y="{H - 4}" text-anchor="middle">Cost of the attempt (Go list price)</text>')
    out.append(f'<text class="axis-label" x="12" y="{(T + H - B) / 2:.1f}" text-anchor="middle" transform="rotate(-90 12 {(T + H - B) / 2:.1f})">Tests passed</text>')
    for a in sorted(attempts, key=lambda a: a["solved"]):
        share = a["tests_passed"] / a["tests_total"]
        cls = "st-solved" if a["solved"] else "st-failed-hollow"
        cx, cy = X(a["cost_usd"]), Y(share)
        out.append(f'<circle class="pt {cls}" cx="{cx:.1f}" cy="{cy:.1f}" r="5.5"/>')
        tip = [["Strategy", names[a["strategy"]]], ["Tests passed", f'{a["tests_passed"]}/{a["tests_total"]}'], ["Cost", fmt_usd(a["cost_usd"])]]
        out.append(f'<circle class="hit" cx="{cx:.1f}" cy="{cy:.1f}" r="9" tabindex="0" role="img" aria-label="{esc(a["task"])}, {esc(names[a["strategy"]])}" {tip_attr(a["task"], tip)}/>')
    out.append("</svg>")
    return "\n".join(out)


def st_lines(cid, title, early):
    W, H, L, R, T, B = 600, 300, 48, 132, 14, 40
    X = lambda v: L + v * (W - L - R)
    Y = lambda v: T + (1 - v) * (H - T - B)
    band = early["random_band"]
    out = svg_open(cid, W, H, title)
    out.append(f'<rect class="st-band" x="{X(0):.1f}" y="{Y(band["hi"]):.1f}" width="{X(1) - X(0):.1f}" height="{Y(band["lo"]) - Y(band["hi"]):.1f}" rx="3"/>')
    for t in (0, 0.25, 0.5, 0.75, 1.0):
        out.append(f'<line class="grid{" st-mid" if t == 0.5 else ""}" x1="{L}" x2="{X(1):.1f}" y1="{Y(t):.1f}" y2="{Y(t):.1f}"/>')
        out.append(f'<text class="tick" x="{L - 8}" y="{Y(t) + 4:.1f}" text-anchor="end">{t * 100:.0f}%</text>')
    for t in (0, 0.2, 0.4, 0.6, 0.8, 1.0):
        out.append(f'<text class="tick" x="{X(t):.1f}" y="{H - B + 16}" text-anchor="middle">{t * 100:.0f}%</text>')
    out.append(f'<text class="axis-label" x="{(L + X(1)) / 2:.1f}" y="{H - 4}" text-anchor="middle">Share of the attempt the predictor has seen</text>')
    out.append(f'<text class="axis-label" x="12" y="{(T + H - B) / 2:.1f}" text-anchor="middle" transform="rotate(-90 12 {(T + H - B) / 2:.1f})">Pairs ordered right</text>')
    out.append(f'<text class="corner" x="{X(0) + 8:.1f}" y="{Y(band["lo"]) - 6:.1f}">random guess, 95% of tries</text>')
    ends = []
    for n, s in enumerate(early["series"], 1):
        pts = s["points"]
        d = " ".join(f'{"M" if k == 0 else "L"}{X(x):.1f} {Y(v):.1f}' for k, (x, v) in enumerate(pts))
        out.append(f'<path class="st-line st-line-{n}" d="{d}"/>')
        for x, v in pts:
            out.append(f'<circle class="pt st-dot-{n}" cx="{X(x):.1f}" cy="{Y(v):.1f}" r="4"/>')
        ends.append([Y(pts[-1][1]), s["name"], X(pts[-1][0])])
    ends.sort()
    for k in range(1, len(ends)):
        if ends[k][0] - ends[k - 1][0] < 15:
            ends[k][0] = ends[k - 1][0] + 15
    for y, name, x in ends:
        out.append(f'<text class="pt-label" x="{x + 10:.1f}" y="{y + 4:.1f}">{esc(name)}</text>')
    fit = early.get("fitted")
    if fit:
        fx, fy = X(fit["cut"]), Y(fit["value"])
        out.append(f'<circle class="st-fit" cx="{fx:.1f}" cy="{fy:.1f}" r="5"/>')
        out.append(f'<text class="pt-label pt-label-dom" x="{fx - 9:.1f}" y="{fy + 4:.1f}" text-anchor="end">fitted on 47 answers</text>')
        out.append(f'<circle class="hit" cx="{fx:.1f}" cy="{fy:.1f}" r="9" tabindex="0" role="img" aria-label="Fitted model" '
                   f'{tip_attr("Fitted on 47 jev answers", [["Pairs ordered right", st_pct(fit["value"])], ["Shuffled labels reach it", st_pct(fit["permutation_share"])]])}/>')
    for n, s in enumerate(early["series"], 1):
        for x, v in s["points"]:
            tip = [["Seen", st_pct(x)], ["Pairs ordered right", st_pct(v)], ["Pairs", str(s["pairs"])]]
            out.append(f'<circle class="hit" cx="{X(x):.1f}" cy="{Y(v):.1f}" r="9" tabindex="0" role="img" aria-label="{esc(s["name"])} at {st_pct(x)}" {tip_attr(s["name"], tip)}/>')
    out.append("</svg>")
    return "\n".join(out)


def st_columns(cid, title, cats, series, ylabel):
    W, H, L, R, T, B = 600, 250, 48, 12, 18, 40
    group = (W - L - R) / len(cats)
    bw = min(26, group / (len(series) + 1.4))
    Y = lambda v: T + (1 - v) * (H - T - B)
    out = svg_open(cid, W, H, title)
    for t in (0, 0.25, 0.5, 0.75, 1.0):
        out.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{Y(t):.1f}" y2="{Y(t):.1f}"/>')
        out.append(f'<text class="tick" x="{L - 8}" y="{Y(t) + 4:.1f}" text-anchor="end">{t * 100:.0f}%</text>')
    out.append(f'<text class="axis-label" x="12" y="{(T + H - B) / 2:.1f}" text-anchor="middle" transform="rotate(-90 12 {(T + H - B) / 2:.1f})">{esc(ylabel)}</text>')
    for c, cat in enumerate(cats):
        gx = L + c * group + group / 2
        x0 = gx - (len(series) * bw + (len(series) - 1) * 2) / 2
        out.append(f'<text class="tick" x="{gx:.1f}" y="{H - B + 16}" text-anchor="middle">{esc(cat)}</text>')
        for k, s in enumerate(series):
            v = s["values"][c]
            x = x0 + k * (bw + 2)
            top, base = Y(v), Y(0)
            r = min(4, (base - top) / 2)
            d = f"M{x:.1f} {base:.1f} V{top + r:.1f} Q{x:.1f} {top:.1f} {x + r:.1f} {top:.1f} H{x + bw - r:.1f} Q{x + bw:.1f} {top:.1f} {x + bw:.1f} {top + r:.1f} V{base:.1f} Z"
            out.append(f'<path class="{s["cls"]}" d="{d}"/>')
            if s.get("label"):
                out.append(f'<text class="pt-label" x="{x + bw / 2:.1f}" y="{top - 5:.1f}" text-anchor="middle">{v * 100:.0f}%</text>')
            tip = [[s["name"], st_pct(v)]] + (s.get("tip_rows") or [])
            out.append(f'<rect class="hit" x="{x - 1:.1f}" y="{T}" width="{bw + 2:.1f}" height="{base - T:.1f}" tabindex="0" role="img" aria-label="{esc(s["name"])}, {esc(cat)}: {st_pct(v)}" {tip_attr(cat, tip)}/>')
    out.append(f'<line class="axis" x1="{L}" x2="{W - R}" y1="{Y(0):.1f}" y2="{Y(0):.1f}"/>')
    out.append("</svg>")
    return "\n".join(out)


def st_card(cid, title, lede, chart, legend="", note="", wide=False):
    leg = f'<span class="legend">{legend}</span>' if legend else ""
    nt = f'<p class="fine">{note}</p>' if note else ""
    cls = "chart edge-card st-wide" if wide else "chart edge-card"
    return f"""
<figure class="{cls}" id="{cid}">
  <figcaption><span class="chart-title">{esc(title)}</span></figcaption>
  <p class="edge-lede">{lede}</p>
  {leg}
  {chart}
  {nt}
</figure>"""


def study_charts(study):
    sid = study["id"]
    strategies = study["strategies"]
    by_id = {s["id"]: s for s in strategies}
    cards = {}

    gap = study["gap"]["tasks"]
    tot = lambda key: [sum(g[key][0] for g in gap), sum(g[key][1] for g in gap)]
    gap_rows = []
    for g in gap + [{"task": "All five tasks", "public_sol": tot("public_sol"), "public_deepseek": tot("public_deepseek"), "ours": tot("ours")}]:
        gap_rows.append({
            "name": g["task"], "muted": g["task"] == "All five tasks",
            "values": {"ds": st_rate(g["public_deepseek"]), "ours": st_rate(g["ours"]), "sol": st_rate(g["public_sol"])},
            "right": [st_frac(g["public_deepseek"]), st_frac(g["ours"]), st_frac(g["public_sol"])],
            "tip": [["DeepSeek, leaderboard", st_frac(g["public_deepseek"])], ["DeepSeek, this study", st_frac(g["ours"])], ["Sol, leaderboard", st_frac(g["public_sol"])]],
        })
    cards["gap"] = st_card(
        f"gap-{sid}", "On the five tasks where Sol leads, orchestration left DeepSeek where it was",
        "Share of attempts solved. Leaderboard: 5 attempts per model and task. This study: all six strategies together.",
        st_dots(f"gap-svg-{sid}", "Solve rate on five Terminal-Bench 4.1 tasks", gap_rows,
                [{"id": "ds", "cls": "db-a", "r": 5}, {"id": "ours", "cls": "st-ours"}, {"id": "sol", "cls": "st-sol"}],
                "Attempts solved", right_heads=[("Board", "db-a"), ("Study", "st-ours"), ("Sol", "st-sol")], left=176, col=64),
        st_legend([("hollow", "DeepSeek, public leaderboard"), ("ours", "DeepSeek, this study"), ("sol", "GPT-6.2 Sol, public leaderboard")]),
        f'Board and Sol: per-task results of the <a href="{esc(study["gap"]["url"])}">public Terminal-Bench 4.1 leaderboard</a>, read on 2026-12-21. '
        "It used a different agent harness. The tasks were picked because Sol solved at least 3 more of 5 than DeepSeek there. Sol was not run in this study.",
        wide=True,
    )

    pooled = study["pooled"]
    sol_rate = st_rate(tot("public_sol"))
    top5 = max(s["ci95"][1] for s in strategies if s["id"] != "tested")
    srows = []
    for s in strategies:
        srows.append({"name": s["name"], "values": {"v": st_rate([s["solved"], s["attempts"]])}, "ci": {"v": s["ci95"]},
                      "right": [f'{s["solved"]}/{s["attempts"]}'],
                      "tip": [["How", s["description"]], ["Solved", f'{s["solved"]}/{s["attempts"]}'], ["95% range", f'{st_pct(s["ci95"][0])}-{st_pct(s["ci95"][1])}'],
                              ["Tasks", str(len(s["tasks"]))], ["Spent", fmt_usd(s["cost_usd"])]]})
    srows.append({"name": "First five pooled", "muted": True, "values": {"v": st_rate([pooled["solved"], pooled["attempts"]])}, "ci": {"v": pooled["ci95"]},
                  "right": [f'{pooled["solved"]}/{pooled["attempts"]}'],
                  "tip": [["Solved", f'{pooled["solved"]}/{pooled["attempts"]}'], ["95% range", f'{st_pct(pooled["ci95"][0])}-{st_pct(pooled["ci95"][1])}']]})
    cards["strategies"] = st_card(
        f"strategies-{sid}", "No strategy stands out",
        "Share of attempts solved, with the 95% range. The first five strategies fit one shared rate of about 15%.",
        st_dots(f"strategies-svg-{sid}", "Solve rate by strategy", srows, [{"id": "v", "cls": "st-ours"}], "Attempts solved", right_heads=["Solved"]),
        st_legend([("ours", "solve rate"), ("ci", "95% range (Wilson)")]),
        f"With {min(s['attempts'] for s in strategies)} to {max(s['attempts'] for s in strategies)} attempts per strategy the ranges are wide. " +
        (f"The top of the range is at most {st_pct(top5)} for each of the first five, below Sol's {st_pct(sol_rate)} on the five leaderboard tasks, so a jump to Sol's level would show. "
         if top5 < sol_rate else "") +
        "A gain of 10 to 15 points would not. Tested ran later, on 4 of the 9 tasks only.",
    )
    cards["tiles"] = st_card(
        f"tiles-{sid}", "Every graded attempt",
        "One square per attempt, shaded by the share of the task's tests it passed.",
        st_tiles(f"tiles-svg-{sid}", "Every attempt by task and strategy", study), st_tile_legend(),
        "Upper block: Terminal-Bench 4.1. Lower block: Terminal-Bench Science 0.1. A dash means no attempt.",
    )
    att = study["attempts"]
    cards["scatter"] = st_card(
        f"cost-{sid}", "More money per attempt did not buy more tests",
        "Each dot is one attempt. The budget was $1.50 and 90 minutes per attempt.",
        st_scatter(f"cost-svg-{sid}", "Cost of each attempt against the share of tests passed", att, strategies),
        st_legend([("solved", "solved"), ("hollow", "failed")]),
        wide=True,
    )

    early = study["early"]
    n_points = sum(len(s["points"]) for s in early["series"])
    dip = min(early["series"][1]["points"], key=lambda p: p[1])
    cards["early"] = st_card(
        f"early-{sid}", "Nobody could tell early which attempt would fail",
        "Pairs of one solved and one failed attempt at the same task: how often the predictor gives the failed one the higher risk.",
        st_lines(f"early-svg-{sid}", "Early failure prediction against chance", early),
        st_legend([("line-1", early["series"][0]["name"]), ("line-2", early["series"][1]["name"]), ("line-3", early["series"][2]["name"]), ("band", "random guess"), ("fit", "fitted model")]),
        (f'jev drops to {st_pct(dip[1])} at {dip[0] * 100:.0f}% of the work, at the edge of the random band. '
         f'Of {n_points} points on this chart, chance alone puts about {round(n_points * 0.05)} at the edge or outside, so the drop does not mean that jev reads the records backwards. '
         if dip[1] <= early["random_band"]["lo"] + 0.05 else "") +
        f'{esc(early["fitted"]["note"])} {esc(early["behavior"]["note"])} jev is the decision model of TypeSafe; it read the same records.',
        wide=True,
    )

    w = study["warnings"]
    cats = ["task only" if c == 0 else f"{c * 100:.0f}%" for c in w["cuts"]]
    cards["warnings"] = st_card(
        f"warnings-{sid}", "The model often names the real cause early",
        f'DeepSeek reads part of the work and lists three likely causes of failure. Share of {w["failed_attempts"]} failed attempts where one matches the cause the tests found.',
        st_columns(f"warnings-svg-{sid}", "Warnings that name the real cause, by share of the attempt seen", cats,
                   [{"name": "top warning", "cls": "st-col-a", "values": w["first"], "label": True},
                    {"name": "any of top three", "cls": "st-col-b", "values": w["any3"]}], "Failed attempts"),
        st_legend([("dark", "top warning"), ("light", "any of top three")]),
    )
    prow = []
    for k, c in enumerate(cats):
        prow.append({"name": c, "values": {"s": w["p_fail_solved"][k], "f": w["p_fail_failed"][k]},
                     "tip": [["Solved attempts", st_pct(w["p_fail_solved"][k])], ["Failed attempts", st_pct(w["p_fail_failed"][k])]]})
    cards["pfail"] = st_card(
        f"pfail-{sid}", "But it expects solved attempts to fail too",
        f'Mean chance of failure that DeepSeek gives after reading part of the work. {w["solved_attempts"]} solved attempts.',
        st_dots(f"pfail-svg-{sid}", "Predicted chance of failure, solved against failed attempts", prow,
                [{"id": "s", "cls": "st-solved"}, {"id": "f", "cls": "st-failed"}], "Predicted chance of failure"),
        st_legend([("solved", "solved attempts"), ("failed", "failed attempts")]),
    )
    drows = []
    for r in study["doubts"]["rows"]:
        drows.append({"name": r["name"], "values": {"s": st_rate(r["solved"]), "f": st_rate(r["failed"])},
                      "right": [st_frac(r["solved"]), st_frac(r["failed"])],
                      "tip": [["Solved", f'{st_frac(r["solved"])} {r["unit"]}'], ["Failed", f'{st_frac(r["failed"])} {r["unit"]}']]})
    cards["doubts"] = st_card(
        f"doubts-{sid}", "Doubts are everywhere; checking them is what differs",
        "DeepSeek reads each record and marks doubts in the reasoning. Solved attempts checked their doubts with a command more often.",
        st_dots(f"doubts-svg-{sid}", "Doubts in solved and failed attempts", drows,
                [{"id": "s", "cls": "st-solved"}, {"id": "f", "cls": "st-failed"}], "Share", right_heads=["Solved", "Failed"], left=214),
        st_legend([("solved", "solved attempts"), ("failed", "failed attempts")]),
        "Only 6 attempts were solved, so this difference is a lead, not a result.",
        wide=True,
    )

    risk = study["tested_risk"]["drafts"]
    rrows = [{"name": d["name"], "value": d["pass"] / (d["pass"] + d["fail"]), "text": f'{d["pass"]} of {d["pass"] + d["fail"]}' + (", solved" if d["solved"] else ""),
              "strong": d["solved"], "label": d["name"], "tip": [["Checks passed", f'{d["pass"]}/{d["pass"] + d["fail"]}'], ["Task tests", "all pass" if d["solved"] else "fail"]]}
             for d in risk]
    cards["tested"] = st_card(
        f"tested-{sid}", "Where it worked: blind checks picked the only correct draft",
        "risk-scorer-replay, tested strategy. A session that saw only the task wrote executable checks. Only draft 3 passed all of them, and only draft 3 passes the task's own tests.",
        st_hbars(f"tested-svg-{sid}", "Blind check results of three drafts", rrows, 1.0, [0, 0.5, 1.0], lambda t: f"{t * 100:.0f}%", "Checks passed", left=90, right=130),
        wide=True,
    )
    crows = []
    for r in study["checks"]["fail_rate"]:
        crows.append({"name": r["name"], "values": {"s": st_rate(r["solved"]), "f": st_rate(r["failed"])}, "right": [st_frac(r["solved"]), st_frac(r["failed"])],
                      "tip": [["FAIL on solved results", st_frac(r["solved"])], ["FAIL on failed results", st_frac(r["failed"])]]})
    cards["checks"] = st_card(
        f"checks-{sid}", "Blind checks fail broken results more often than good ones",
        "A session sees only the task and one warning and writes an executable check. Every check is run on every saved result of its task.",
        st_dots(f"checks-svg-{sid}", "Share of check runs that fail, on solved and failed results", crows,
                [{"id": "s", "cls": "st-solved"}, {"id": "f", "cls": "st-failed"}], "Check runs that fail", right_heads=["Solved", "Failed"]),
        st_legend([("solved", "on solved results"), ("failed", "on failed results")]),
    )
    wrows = []
    for r in study["checks"]["warnings"]:
        wrows.append({"name": r["name"], "values": {"c": st_rate(r["confirmed"]), "a": st_rate(r["false_alarm"])}, "right": [st_frac(r["confirmed"]), st_frac(r["false_alarm"])],
                      "tip": [["Correct warnings confirmed", st_frac(r["confirmed"])], ["Solved attempts failed", st_frac(r["false_alarm"])]]})
    cards["family"] = st_card(
        f"family-{sid}", "A second model family confirms more, with false alarms",
        "Share of correct warnings that the check confirmed, and share of solved attempts that a check wrongly failed.",
        st_dots(f"family-svg-{sid}", "Confirmed warnings and false alarms by check author", wrows,
                [{"id": "c", "cls": "st-ours"}, {"id": "a", "cls": "st-failed"}], "Share", right_heads=["Confirmed", "Alarms"], col=74),
        st_legend([("ours", "correct warnings confirmed"), ("failed", "solved attempts failed")]),
        "Both glm false alarms came from broken checks, not from a different reading of the task.",
    )
    rep = study["repair"]
    for arm, title in (("check", "Fix until the failing checks pass"), ("review", "Re-read the task, then fix")):
        rows = []
        for c in rep["cases"]:
            a = c[arm]
            rows.append({"name": f'{c["task"]}, {c["strategy"]}', "label": c["task"], "values": {"a": c["before"], "b": a["after"]},
                         "right": [f'{a["checks_green"]}/{a["checks"]}', "yes" if a["solved"] else "no"],
                         "tip": [["Tests before", st_pct(c["before"])], ["Tests after", st_pct(a["after"])], ["Checks green after", f'{a["checks_green"]}/{a["checks"]}'], ["Solved", "yes" if a["solved"] else "no"]]})
        green = sum(c[arm]["checks_green"] for c in rep["cases"])
        total = sum(c[arm]["checks"] for c in rep["cases"])
        solved = sum(c[arm]["solved"] for c in rep["cases"])
        cards[f"repair-{arm}"] = st_card(
            f"repair-{arm}-{sid}", f"{title}: {solved} of {len(rep['cases'])} solved, {green} of {total} checks green",
            esc(rep["arms"][arm]),
            st_dots(f"repair-{arm}-svg-{sid}", title, rows, [{"id": "a", "cls": "db-a", "r": 5}, {"id": "b", "cls": "db-b"}],
                    "Tests passed", right_heads=["Checks", "Solved"], left=232),
            legend_key("a", "before") + legend_key("b", "after"),
        )

    sp = sorted(study["spend"], key=lambda s: -s["usd"])
    xmax = max(s["usd"] for s in sp)
    ticks = [0, 5, 10, 15, 20] if xmax > 15 else [0, 2, 4, 6]
    sprows = [{"name": s["label"], "value": s["usd"], "text": f'${s["usd"]:.2f}', "strong": True, "label": s["label"], "tip": [["Spent", fmt_usd(s["usd"])], ["Basis", s["basis"]]]} for s in sp]
    cards["spend"] = st_card(
        f"spend-{sid}", f'Where the {fmt_usd(study["spend_total_usd"])} went',
        "Go list price. Gateway rows count DeepSeek double in Go's weekday peak hours, as Go does.",
        st_hbars(f"spend-svg-{sid}", "Spend by experiment", sprows, max(ticks[-1], xmax), ticks, lambda t: f"${t:g}", "US dollars", left=220),
        wide=True,
    )
    return cards


def study_page(ctx, study, og=None, archive=None):
    sid = study["id"]
    c = study_charts(study)
    n_att = len(study["attempts"])
    spent = fmt_usd(study["spend_total_usd"])
    study_desc = (
        f'{study["model"]["name"]} in {len(study["strategies"])} orchestration strategies on {len(study["tasks"])} hard agent tasks: '
        f"{n_att} graded attempts, {spent} spent. No strategy came near a frontier model."
    )
    api = f"{API}/studies/{sid}.json"
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/benchmarks/#studies">Studies</a> / Orchestration</p>
  <p class="eyebrow">Study of {esc(study["date"])}</p>
  <h1>{esc(study["title"])}</h1>
  <p class="lead">{esc(study["summary"])}</p>
  <dl class="stats">
    <div><dt>Graded attempts</dt><dd>{n_att}</dd></div>
    <div><dt>Tasks</dt><dd>{len(study["tasks"])}</dd></div>
    <div><dt>Strategies</dt><dd>{len(study["strategies"])}</dd></div>
    <div><dt>Spent</dt><dd>{esc(spent)}</dd></div>
  </dl>
  <nav class="bench-nav" aria-label="Study sections">
    <a href="#gap">The gap</a>
    <a href="#strategies">Strategies</a>
    <a href="#early">Early warning</a>
    <a href="#checks">Checks and repair</a>
    <a href="#takeaways">Takeaways</a>
    <a href="#method">Method</a>
  </nav>
</section>
<section class="wrap block" id="gap" aria-labelledby="gap-h">
  <h2 id="gap-h" class="sr-only">The gap</h2>
  <div class="edge-grid st-grid">{c["gap"]}</div>
</section>
<section class="wrap block" id="strategies" aria-labelledby="strategies-h">
  <h2 id="strategies-h">Six ways to organise the same model</h2>
  <div class="edge-grid st-grid">{c["strategies"]}{c["tiles"]}{c["scatter"]}</div>
  <dl class="st-defs">{"".join(f'<div><dt>{esc(s["name"])}</dt><dd>{esc(s["description"])}</dd></div>' for s in study["strategies"])}</dl>
</section>
<section class="wrap block" id="early" aria-labelledby="early-h">
  <h2 id="early-h">Can anyone tell early that an attempt is failing?</h2>
  <div class="edge-grid st-grid">{c["early"]}{c["warnings"]}{c["pfail"]}{c["doubts"]}</div>
</section>
<section class="wrap block" id="checks" aria-labelledby="checks-h">
  <h2 id="checks-h">Blind checks: good for choosing, bad for repairing</h2>
  <div class="edge-grid st-grid">{c["tested"]}{c["checks"]}{c["family"]}{c["repair-check"]}{c["repair-review"]}</div>
</section>
<section class="wrap block" id="takeaways" aria-labelledby="takeaways-h">
  <h2 id="takeaways-h">Takeaways</h2>
  <ul class="proof st-takeaways">
    <li><a href="#tested-{sid}"><b>Choose with checks.</b> Blind executable checks were the only step that clearly changed a result: they picked the one correct draft out of three.</a></li>
    <li><a href="#repair-check-{sid}"><b>Do not repair to a check.</b> Given failing checks, the model makes the checks pass and stops. Where the check was wrong, it fixes the check's version of the problem.</a></li>
    <li><a href="#repair-review-{sid}"><b>Re-read the task.</b> A fresh session told only that the result fails solved 2 of 6 failed results and raised the share of passed tests in 2 more.</a></li>
    <li><a href="#early-{sid}"><b>No early alarm.</b> Neither the model nor jev ranked failing attempts above chance from a partial record.</a></li>
  </ul>
</section>
<section class="wrap block" id="cost" aria-labelledby="cost-h">
  <h2 id="cost-h" class="sr-only">Cost</h2>
  <div class="edge-grid st-grid">{c["spend"]}</div>
</section>
<section class="method wrap" id="method" aria-labelledby="method-h">
  <h2 id="method-h">Method</h2>
  <dl class="defs">
    <div><dt>Model</dt><dd>{esc(study["model"]["name"])} through {esc(study["model"]["route"])}. Reference: {esc(study["model"]["reference"])}.</dd></div>
    <div><dt>Tasks</dt><dd>5 tasks from Terminal-Bench 4.1: every task where Sol solved at least 3 more of 5 attempts than DeepSeek on the public leaderboard. 4 tasks from Terminal-Bench Science 0.1, out of 10 drawn with a fixed seed. No GPU, at most 4 GB of memory.</dd></div>
    <div><dt>Attempt</dt><dd>{esc(study["setup"]["harness"])}. {study["setup"]["minutes_per_attempt"]} minutes and ${study["setup"]["usd_per_attempt"]:.2f} per attempt. Solved means that all of the task's own tests pass. Harbor runs them after the attempt.</dd></div>
    <div><dt>Rules</dt><dd>Each experiment had a written rule with its primary measure and pass threshold before it ran. Most rules ended "unclear": the effect went the expected way but did not reach the threshold.</dd></div>
    <div><dt>Pairs</dt><dd>Predictors are scored only within a task: a pair is one solved and one failed attempt at the same task, which removes task difficulty. 20 such pairs exist. Permutation tests shuffle the labels within each task.</dd></div>
    <div><dt>Cost</dt><dd>OpenCode Go list price: $0.15 input, $0.003 cached input and $0.60 output per 1M tokens for DeepSeek, counted double in Go's weekday peak hours; glm-5.3-flash $0.15, $0.03 and $0.50. jev cost is a calculation from input tokens.</dd></div>
    <div><dt>Limits</dt><dd>One model, 9 tasks, 6 solved attempts out of 40 in the first five strategies. Attempts ran at different hours on a shared subscription. The early-warning and check experiments replay saved results; heat-pump-warranty could not be replayed and is left out of the check numbers.</dd></div>
    <div><dt>Not published</dt><dd>{esc(study["not_published"])} The Terminal-Bench Science authors ask that task texts, solutions and agent records are not published.</dd></div>
  </dl>
</section>
<section class="api wrap" id="api" aria-labelledby="api-h">
  <h2 id="api-h">Data</h2>
  <div class="endpoints">{endpoint_row(api, f"GET {api}", "Every number on this page: attempts, strategies, early-warning series, checks, repair cases and spend")}{endpoint_row(f"/archive/{archive}", f"GET /archive/{archive}", "The same data, frozen at publication: cite this file, it never changes") if archive else ""}</div>
</section>"""
    ds = dataset_ld(
        ctx, study["title"], study["summary"], f"/studies/{sid}/", study["version"],
        [(api, "application/json")] + ([(f"/archive/{archive}", "application/json")] if archive else []),
        ["solve rate", "share of tests passed", "pairwise concordance", "cost per attempt"],
        ["LLM agents", "orchestration", "Terminal-Bench", "DeepSeek", "early failure prediction", "test generation"],
        "DeepSeek V4.1 Flash 1214 runs hard agent tasks in Docker under six orchestration strategies; each task's own tests grade the result.",
    )
    write_page(ctx, f"/studies/{sid}/", study["title"], study_desc, body, og=og, crumbs=[("Studies", "/benchmarks/#studies"), (study["title"], f"/studies/{sid}/")], jsonld=[ds], lastmod=study["version"])


DEC_SCALES = [
    ("decision_index", "Decision Index", "Decision Index, full score"),
    ("jevbench_e2", "JevBench epoch 2", "JevBench epoch 2, intelligence"),
    ("jevbench_e1", "JevBench epoch 1", "JevBench epoch 1, intelligence"),
]


def fmt_dec_price(x):
    if x is None:
        return "-"
    return f"${x:.2f}" if x >= 0.1 else f"${x:.4f}".rstrip("0") if round(x, 3) != x else f"${x:.3f}"


def dec_price_text(m):
    p = m["price"]
    text = fmt_dec_price(p["usd_per_1k"])
    if p["promo_until"]:
        text += f' ({fmt_dec_price(p["current_usd_per_1k"])} until {p["promo_until"]})'
    return text


def dec_tip(m):
    rows = [["Price per 1,000 decisions", dec_price_text(m)]]
    rows += [[label, f'{m["scores"][k]:.1f}'] for k, label, _ in DEC_SCALES if m["scores"][k] is not None]
    j = m["jevbench"]
    if j:
        rows.append(["Calibration", f'{j["calibration"]:.0f}'])
        if j["p50_s"]:
            rows.append(["Median latency", f'{j["p50_s"] * 1000:.0f} ms'])
    return rows


def render_decision_chart(doc, key, axis):
    pts = [m for m in doc["models"] if m["scores"][key] is not None and m["price"]["usd_per_1k"]]
    if len(pts) < 2:
        return ""
    W, H = 720, 400
    ml, mr, mt, mb = 52, 28, 18, 46
    prices = [m["price"]["usd_per_1k"] for m in pts]
    lo, hi = min(prices) / 1.4, max(prices) * 1.5
    top = min(100, math.ceil((max(m["scores"][key] for m in pts) + 4) / 10) * 10)
    pw, ph = W - ml - mr, H - mt - mb
    front = set(doc["pareto"][key])

    def pos(m):
        x = (math.log10(m["price"]["usd_per_1k"]) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))
        return ml + x * pw, mt + ph - m["scores"][key] / top * ph

    out = svg_open(f"dec-{key}", W, H, f"{axis} against price per 1,000 decisions")
    for y in range(0, top + 1, 10):
        yy = mt + ph - y / top * ph
        out.append(f'<line class="{"axis" if y == 0 else "grid"}" x1="{ml}" x2="{W - mr}" y1="{yy:.1f}" y2="{yy:.1f}"/>')
        out.append(f'<text class="tick" x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end">{y}</text>')
    for t in nice_log_ticks(lo, hi):
        xx = ml + (math.log10(t) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * pw
        out.append(f'<line class="grid" x1="{xx:.1f}" x2="{xx:.1f}" y1="{mt}" y2="{mt + ph}"/>')
        out.append(f'<text class="tick" x="{xx:.1f}" y="{mt + ph + 18}" text-anchor="middle">{esc(fmt_dec_price(t))}</text>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 6}" text-anchor="middle">USD per 1,000 decisions of 1,000 input tokens, log scale</text>')
    out.append(f'<text class="axis-label" x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">{esc(axis)}</text>')
    line = sorted((m for m in pts if m["id"] in front), key=lambda m: m["price"]["usd_per_1k"])
    if len(line) > 1:
        out.append('<polyline class="frontier" points="' + " ".join(f"{pos(m)[0]:.1f},{pos(m)[1]:.1f}" for m in line) + '"/>')
    for m in sorted(pts, key=lambda m: m["id"] in front):
        x, y = pos(m)
        out.append(f'<circle class="pt {"pt-front" if m["id"] in front else "pt-dom"}" cx="{x:.1f}" cy="{y:.1f}" r="5"/>')
    out.extend(place_fit_labels(pts, {m["id"] for m in pts}, pos, (ml - 6, mt, W - 4, mt + ph), {m["id"] for m in pts} - front, [[pos(m) for m in line]]))
    for m in pts:
        x, y = pos(m)
        title = m["name"] + ("  -  Pareto" if m["id"] in front else "")
        aria = f'{m["name"]}: {axis} {m["scores"][key]:.1f}, {dec_price_text(m)} per 1,000 decisions'
        out.append(f'<circle class="hit" cx="{x:.1f}" cy="{y:.1f}" r="11" tabindex="0" role="img" aria-label="{esc(aria)}" {tip_attr(title, dec_tip(m))}/>')
    out.append("</svg>")
    return "\n".join(out)


def decision_cards(doc, by_id):
    picks, limits = doc["picks"], doc["thresholds"]

    def card(role, mid, stats, why, main=False):
        m = by_id[mid]
        spans = "".join(f"<span>{esc(k)} <b>{esc(v)}</b></span>" for k, v in [("per 1,000", dec_price_text(m))] + stats)
        return (
            f'<div class="pick-card{" main" if main else ""}"><p class="pick-role">{esc(role)}</p><h3>{esc(m["name"])}</h3>'
            f'<div class="pick-stats">{spans}</div><p>{why}</p></div>'
        )

    def scores(m):
        return [(label, f'{m["scores"][k]:.1f}') for k, label, _ in DEC_SCALES if m["scores"][k] is not None]

    out = []
    if picks["value"]:
        m = by_id[picks["value"]]
        twins = [
            t["name"] for t in doc["models"]
            if t["id"] != m["id"] and t["price"]["usd_per_1k"] == m["price"]["usd_per_1k"] and t["scores"]["decision_index"] is not None
            and m["scores"]["decision_index"] is not None and abs(t["scores"]["decision_index"] - m["scores"]["decision_index"]) <= limits["tie_band"]
        ]
        why = f'The cheapest model within {limits["near_best"]} points of the best one in every table that lists it.'
        if twins:
            why += f' {esc(", ".join(twins))} has the same price and is within {limits["tie_band"]} points in Decision Index.'
        out.append(card("Start here", m["id"], scores(m), why, True))
    tops = {}
    for k, label, _ in DEC_SCALES:
        tops.setdefault(picks["accuracy"][k], []).append(label)
    leaders = "".join(
        f'<li><b>{esc(by_id[mid]["name"])}</b> {esc(" and ".join(labels))}, {esc(dec_price_text(by_id[mid]))} per 1,000</li>' for mid, labels in tops.items()
    )
    out.append(
        f'<div class="pick-card"><p class="pick-role">Highest accuracy</p><ul class="pick-rest">{leaders}</ul>'
        "<p>First in each table among the models with an API price.</p></div>"
    )
    m = by_id[picks["cheapest"]["decision_index"]]
    out.append(card("Lowest price", m["id"], scores(m), "The best Decision Index score at up to $0.01 per 1,000 decisions."))
    m = by_id[picks["latency"]]
    out.append(card("Fastest answer", m["id"], [("median", f'{m["jevbench"]["p50_s"] * 1000:.0f} ms'), ("95%", f'{m["jevbench"]["p95_s"] * 1000:.0f} ms')], "The lowest median latency that JevBench measured through a hosted API."))
    if picks["media"]:
        m = by_id[picks["media"]]
        out.append(card("Images and audio", m["id"], [("inputs", ", ".join(m["inputs"]))], "The most accurate model in JevBench epoch 2 that accepts audio. Both benchmarks here use text, so test it on your own media."))
    return "".join(out)


DECISION_PRESETS_SCHEMA = 1
DECISIONS_CSV_HEAD = [
    "model", "id", "vendor", "usd_per_1k", "current_usd_per_1k", "promo_until", "free_offer",
    "decision_index", "decision_index_public", "jevbench_e2", "jevbench_e1", "calibration", "p50_s", "p95_s", "jevbench_measured_on",
    "context", "inputs", "open_weights", "pareto", "vercel", "openrouter", "opencode_go",
]


def decision_refs(m):
    refs = {}
    for o in m["offers"]:
        key = o["catalog"].replace("-", "_")
        ref = {"id": o["id"], "usd_per_1k": o["usd_per_1k"], "free": o["usd_per_1k"] == 0}
        if key not in refs or (not refs[key]["usd_per_1k"] and ref["usd_per_1k"]):
            refs[key] = ref
    return refs


def decisions_csv(doc):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(DECISIONS_CSV_HEAD)
    for m in doc["models"]:
        p, s, j, refs = m["price"], m["scores"], m["jevbench"] or {}, decision_refs(m)
        row = [
            m["name"], m["id"], m["vendor"], p["usd_per_1k"], p["current_usd_per_1k"], p["promo_until"], p["free_offer"],
            s["decision_index"], (m["decision_index"] or {}).get("public"), s["jevbench_e2"], s["jevbench_e1"], j.get("calibration"), j.get("p50_s"), j.get("p95_s"), j.get("measured_on"),
            m["context"], " ".join(m["inputs"] or []), m["open_weights"], " ".join(m["pareto"]),
        ] + [(refs.get(c) or {}).get("id") for c in ("vercel", "openrouter", "opencode_go")]
        w.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


def decision_presets(doc, base):
    by_id = {m["id"]: m for m in doc["models"]}
    lim, picks = doc["thresholds"], doc["picks"]

    def ref(mid, **extra):
        m = by_id[mid]
        return {
            "id": mid, "name": m["name"], "vendor": m["vendor"], **extra, "usd_per_1k": m["price"]["usd_per_1k"], "context": m["context"],
            "refs": decision_refs(m),
        }

    tasks = {}
    for t in doc["tasks"]:
        def score(mid):
            return by_id[mid]["decision_index"]["tasks"][t["id"]]

        ok = [
            m["id"] for m in doc["models"]
            if m["price"]["usd_per_1k"] and m["decision_index"] and m["decision_index"]["tasks"][t["id"]] is not None and m["id"] not in t["excluded"]
        ]
        tasks[t["id"]] = {
            "label": t["label"], "benchmarks": t["benchmarks"], "pick": ref(t["pick"], score=score(t["pick"])),
            "best": t["best"], "low_price": t["low_price"],
            "candidates": [ref(mid, score=score(mid)) for mid in sorted(ok, key=lambda i: (-score(i), by_id[i]["price"]["usd_per_1k"]))[:ROLES_CANDIDATES]],
        }
    needs = {
        "start": (picks["value"], doc["method"]["value"]),
        "lowest_price": (picks["cheapest"]["decision_index"], "The best Decision Index score at up to $0.01 per 1,000 decisions."),
        "latency": (picks["latency"], "The lowest median latency that JevBench measured through a hosted API."),
        "calibration": (picks["calibration"]["e2"], "The best calibration in JevBench epoch 2. Use it when you act only above a probability threshold."),
        "audio": (picks["media"], "The most accurate model in JevBench epoch 2 that accepts audio. The benchmark itself uses text."),
    }
    return {
        "schema": DECISION_PRESETS_SCHEMA,
        "data_version": doc["version"],
        "source": f"{base}{API}/decisions.json",
        "page": f"{base}/decisions/",
        "scope": doc["scope"],
        "refs": "refs holds the model id to send to each gateway: vercel (Vercel AI Gateway), openrouter (OpenRouter), opencode_go (OpenCode Go). free is true when that gateway lists only a free offer, which can have rate limits. A null price means that the gateway does not state it.",
        "price": doc["method"]["price"],
        "rules": {
            "task": f'{doc["method"]["tasks"]} candidates holds the {ROLES_CANDIDATES} highest scores.',
            "price_limit": "The highest score in each table among models at or below the limit. Do not compare scores between tables.",
        },
        "needs": {k: {"rule": rule, "pick": ref(mid)} for k, (mid, rule) in needs.items() if mid},
        "tasks": tasks,
        "price_limits": [
            {"max_usd_per_1k": b["max_usd_per_1k"], "best": {k: ref(mid, score=by_id[mid]["scores"][k]) for k, mid in b["best"].items() if mid}}
            for b in doc["budgets"]
        ],
        "thresholds": lim,
        "license": doc["license"],
    }


def decisions_page(ctx, doc):
    by_id = {m["id"]: m for m in doc["models"]}
    bad = [m["url"] for m in doc["open_models"] if not re.fullmatch(r"https://huggingface\.co/[\w.-]+/[\w.-]+/?", m["url"])]
    if bad:
        raise SystemExit(f"decisions.json: unexpected model URL {bad[0]!r}")
    lim = doc["thresholds"]
    measured = [m for m in doc["models"] if any(v is not None for v in m["scores"].values())]
    src = {s["id"]: s for s in doc["sources"]}
    blurbs = {
        "decision_index": "Accuracy on private tests: 60% on the same skills as the public benchmarks, 40% on new domains. Gemini, OpenAI, Bison and Groundhog models are not in this table.",
        "jevbench_e2": "The newest JevBench question set. Only the most recent models were measured on it.",
        "jevbench_e1": "The earlier JevBench question set. It has the most hosted models. Do not compare its numbers with epoch 2: the questions differ.",
    }
    legend = (
        '<span class="legend"><svg class="key" width="22" height="10" aria-hidden="true"><line x1="1" y1="5" x2="21" y2="5" class="key-line"/><circle cx="11" cy="5" r="4" class="key-front"/></svg>Pareto line '
        '<svg class="key" width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4" class="key-dom"/></svg>Another model is cheaper or equal in price, and scores higher</span>'
    )
    tabs, panels = [], []

    def add(key, label, n, inner):
        sel = "false" if tabs else "true"
        tabs.append(f'<button type="button" role="tab" id="tab-{key}" aria-controls="run-{key}" aria-selected="{sel}" data-run="{key}">{esc(label)}<span class="tab-n">{n}</span></button>')
        panels.append(f'<section class="run" role="tabpanel" id="run-{key}" aria-labelledby="tab-{key}" data-run="{key}">{inner}</section>')

    ties = f' Decision Index treats scores within {lim["tie_band"]} points as a tie.'
    for key, label, axis in DEC_SCALES:
        chart = render_decision_chart(doc, key, axis)
        if not chart:
            continue
        front = " -> ".join(f'{by_id[i]["name"]} ({fmt_dec_price(by_id[i]["price"]["usd_per_1k"])})' for i in doc["pareto"][key])
        add(key, label, sum(1 for m in doc["models"] if m["scores"][key] is not None), f"""
  <p class="run-blurb">{esc(blurbs[key])}</p>
  <figure class="chart"><figcaption><span class="chart-title">{esc(label)} vs price</span>{legend}</figcaption>
    {chart}
  </figure>
  <p class="fine">Pareto line, from cheap to accurate: {esc(front)}. Point at a dot to see its numbers.{ties if key == "decision_index" else ""}</p>""")
    open_rows = "".join(
        f'<tr><th scope="row" class="text"><a href="{esc(m["url"])}" rel="noopener">{esc(m["name"])}</a></th><td class="num">{m["score"]:.1f}</td><td class="num">{m["public"]:.1f}</td>'
        f'<td class="num">{f"""{m["params_b"]:.1f}B""" if m["params_b"] else "-"}</td><td class="text">{esc(m["base_model"] or "-")}</td>'
        f'<td class="text">{f"""{m["jevbench"]["intelligence"]:.1f} (epoch {m["jevbench"]["pool"][1:]})""" if m["jevbench"] else "-"}</td></tr>'
        for m in doc["open_models"]
    )
    add("open", "Run it yourself", len(doc["open_models"]), f"""
  <p class="run-blurb">The {len(doc["open_models"])} highest Decision Index scores among models that have a public Hugging Face page and no price in the three catalogs. You need your own GPU, so there is no price to compare. Read each licence before you use the weights.</p>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Models to run yourself</caption><thead><tr><th scope="col">Model</th><th scope="col" class="num">Decision Index</th><th scope="col" class="num">Public part</th><th scope="col" class="num">Parameters</th><th scope="col">Base model</th><th scope="col">JevBench</th></tr></thead><tbody>{open_rows}</tbody></table></div>""")

    def task_cell(mid, tid):
        m = by_id[mid]
        return f'<b>{esc(m["name"])}</b> <span class="of">{m["decision_index"]["tasks"][tid]:.1f}, {esc(fmt_dec_price(m["price"]["usd_per_1k"]))}</span>'

    task_rows = "".join(
        f'<tr><th scope="row" class="text">{esc(t["label"])}</th><td class="text"><b>{esc(by_id[t["pick"]]["name"])}</b> <span class="of">{by_id[t["pick"]]["context"] / 1000:.0f}K context</span></td><td class="text">{task_cell(t["best"], t["id"])}</td>'
        f'<td class="text">{task_cell(t["low_price"], t["id"])}</td><td class="text">{esc(", ".join(t["benchmarks"]))}</td></tr>'
        for t in doc["tasks"]
    )
    excluded = sorted({by_id[i]["name"] for t in doc["tasks"] for i in t["excluded"]})
    cols = sorted((m for m in doc["models"] if m["jevbench"] and m["jevbench"]["use_cases"]), key=lambda m: -m["jevbench"]["intelligence"])
    case_rows = []
    for c in doc["use_cases"]:
        vals = [(m["jevbench"]["use_cases"].get(c["id"]) or {}).get("score") for m in cols]
        best = max((v for v in vals if v is not None), default=None)
        if best is None:
            continue
        cells = "".join(f'<td class="num">{"-" if v is None else f"<b>{v:.0f}</b>" if v == best else f"{v:.0f}"}</td>' for v in vals)
        case_rows.append(f'<tr><th scope="row" class="text">{esc(c["label"])}</th>{cells}</tr>')
    case_head = "".join(f'<th scope="col" class="num">{esc(m["name"])}</th>' for m in cols)

    def best_cell(mid, key):
        if not mid:
            return '<td class="text">-</td>'
        m = by_id[mid]
        return f'<td class="text"><b>{esc(m["name"])}</b> <span class="of">{m["scores"][key]:.1f}, {esc(fmt_dec_price(m["price"]["usd_per_1k"]))}</span></td>'

    budget_rows = "".join(
        f'<tr><th scope="row" class="text">Up to {esc(fmt_dec_price(b["max_usd_per_1k"]))}</th>{"".join(best_cell(b["best"][k], k) for k, _, _ in DEC_SCALES)}</tr>'
        for b in doc["budgets"]
    )
    promos = [m for m in doc["models"] if m["price"]["promo_until"]]
    price_notes = [
        f'{esc(m["name"])} costs {esc(fmt_dec_price(m["price"]["current_usd_per_1k"]))} until {esc(m["price"]["promo_until"])} and {esc(fmt_dec_price(m["price"]["usd_per_1k"]))} after that (<a href="{esc(m["price"]["promo_source"])}" rel="noopener">vendor page</a>). The tables use the later price.'
        for m in promos
    ]
    free = [m["name"] for m in doc["models"] if m["price"]["free_offer"]]
    if free:
        price_notes.append(f'Free offers exist for {esc(", ".join(free))}. Free endpoints usually have rate limits and can end without notice, so use them for trials.')
    flat = [m for m in doc["models"] if m["price"]["per_request"]]
    price_notes += [f'{esc(m["name"])} charges a fixed {esc(fmt_dec_price(m["price"]["usd_per_1k"]))} per 1,000 requests, whatever the input length.' for m in flat]
    g = next(x for x in doc["general_llms"] if x["key"] == doc["picks"]["general_llm"])
    top_e1 = by_id[doc["picks"]["accuracy"]["jevbench_e1"]]
    price_notes.append(
        f'If an answer may take about {g["p50_s"]:.0f} seconds, also try a general model. {esc(g["name"])} scored {g["intelligence"]:.1f} in JevBench epoch 1 at about {esc(fmt_dec_price(g["usd_per_1k"]))} per 1,000 decisions. '
        f'The best decision model there, {esc(top_e1["name"])}, scored {top_e1["scores"]["jevbench_e1"]:.1f} with a median of {top_e1["jevbench"]["p50_s"]:.2f} seconds.'
    )

    rows = []
    for m in doc["models"]:
        j, d = m["jevbench"], m["decision_index"]
        tags = []
        if m["pareto"]:
            tags.append('<span class="tag tag-front">Pareto</span>')
        if m["disagreement"]:
            x = m["disagreement"]
            tags.append(f'<span class="tag tag-warn" title="Among {x["of"]} models that both measured">Sources disagree: {x["decision_index_rank"]} vs {x["jevbench_rank"]} of {x["of"]}</span>')
        if m["price"]["free_offer"]:
            tags.append('<span class="tag">Free offer</span>')
        if d and d["public_gap"] > lim["max_public_gap"]:
            tags.append(f'<span class="tag tag-warn" title="Public score minus full score">Public tests +{d["public_gap"]:.0f}</span>')
        note = f'<p class="note">{esc(m["note"])}</p>' if m["note"] else ""

        def num(v, text, title=""):
            return f'<td class="num" data-v="{-1 if v is None else v}"{f""" title="{esc(title)}" """ if title else ""}>{"-" if v is None else esc(text)}</td>'

        p = m["price"]["usd_per_1k"]
        where = ", ".join(sorted({{"vercel": "Vercel", "openrouter": "OpenRouter", "opencode-go": "OpenCode Go"}[o["catalog"]] for o in m["offers"]}))
        rows.append(
            f'<tr><th scope="row" class="text" data-v="{esc(m["name"].lower())}"><div class="model"><span class="mname">{esc(m["name"])}</span><span class="vendor">{esc(m["vendor"])}</span></div><div class="tags">{"".join(tags)}</div>{note}</th>'
            f'<td class="num" data-v="{p if p else 0}" title="{esc(dec_price_text(m))}">{esc(fmt_dec_price(p)) if p else "free only"}</td>'
            + num(m["scores"]["decision_index"], f'{m["scores"]["decision_index"] or 0:.1f}')
            + num(m["scores"]["jevbench_e2"], f'{m["scores"]["jevbench_e2"] or 0:.1f}')
            + num(m["scores"]["jevbench_e1"], f'{m["scores"]["jevbench_e1"] or 0:.1f}')
            + num(j and j["calibration"], f'{j["calibration"]:.1f}' if j else "", f'JevBench epoch {j["pool"][1:]}' if j else "")
            + num(j and j["p50_s"], f'{j["p50_s"] * 1000:.0f} ms' if j and j["p50_s"] else "")
            + num(m["context"], f'{(m["context"] or 0) / 1000:.0f}K')
            + f'<td class="text" data-v="{esc(where)}">{esc(where)}</td><td class="text" data-v="{esc((j or {}).get("measured_on") or "")}">{esc((j or {}).get("measured_on") or "-")}</td></tr>'
        )
    heads = [("Model", "text"), ("Price per 1,000", "num"), ("Decision Index", "num"), ("JevBench epoch 2", "num"), ("JevBench epoch 1", "num"), ("Calibration", "num"), ("Median latency", "num"), ("Context", "num"), ("Catalogs", "text"), ("JevBench run", "text")]
    head = "".join(f'<th scope="col" class="{t}"><button type="button" class="sort" data-type="{t}">{esc(h)}</button></th>' for h, t in heads)
    src_rows = "".join(
        f'<tr><th scope="row" class="text"><a href="{esc(s["url"])}" rel="noopener">{esc(s["name"])}</a></th><td class="text">{esc(s.get("release") or "-")}</td><td class="text">{esc(s["verdict"])}</td><td class="text">{esc(s["note"])}</td></tr>'
        for s in doc["sources"]
    )
    calibration = " and ".join(
        f'{esc(by_id[mid]["name"])} leads in JevBench epoch {pool[1:]} with {by_id[mid]["jevbench"]["calibration"]:.0f} of 100'
        for pool, mid in sorted(doc["picks"]["calibration"].items(), reverse=True)
    )
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / Decision models</p>
  <p class="eyebrow">{len(doc["models"])} models in catalogs, {len(measured)} measured, updated {esc(doc["version"])}</p>
  <h1>Which decision model to use, and what it costs</h1>
  <p class="lead">A decision model picks from options that you give it and returns a probability for each one. Use it for routing, moderation, ranking and checks. This page puts two public benchmarks, JevBench and Decision Index, next to the API prices from Vercel AI Gateway, OpenRouter and OpenCode Go.</p>
  <p class="fine">Data: <a href="/api/v1/decisions.json">decisions.json</a>, <a href="/api/v1/decisions.csv">decisions.csv</a>. Picks with model ids for each gateway: <a href="/api/v1/presets/decisions.json">presets/decisions.json</a>. These models are not in the <a href="/overall/">overall index</a>, because they do a different job.</p>
</section>
<section class="wrap block" id="picks">
  <h2>What to use</h2>
  <div class="dec-picks">{decision_cards(doc, by_id)}</div>
  <p class="fine">Prices are per 1,000 decisions of 1,000 input tokens each. If you act only when the probability is above a threshold, look at calibration: {calibration}.</p>
</section>
<section class="wrap block results" id="pareto" aria-label="Accuracy against price">
  <h2>Accuracy vs price</h2>
  <div class="tabs" role="tablist" aria-label="Benchmark tables">{"".join(tabs)}</div>
  {"".join(panels)}
</section>
<section class="wrap block" id="tasks">
  <h2>Which model for which task</h2>
  <p class="run-blurb">The pick is the best model at up to {esc(fmt_dec_price(lim["task_budget"]))} when it is within {lim["task_near"]} points of the best model at any price. Otherwise the pick is the best model.</p>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Picks per task</caption><thead><tr><th scope="col">Task</th><th scope="col">Pick</th><th scope="col">Best at any price</th><th scope="col">Best at up to {esc(fmt_dec_price(lim["task_budget"]))}</th><th scope="col">Benchmarks</th></tr></thead><tbody>{task_rows}</tbody></table></div>
  <p class="fine">Mean score of the named public benchmarks, from Decision Index. Gemini, OpenAI, Bison and Groundhog are not in it, so this table cannot pick them.{f" Left out of the picks: {esc(', '.join(excluded))}. Their public score is more than {lim['max_public_gap']} points above their full score, which can mean that they were trained on the public tests." if excluded else ""}</p>
  <h3>JevBench epoch 2 by use case</h3>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">JevBench epoch 2 scores by use case</caption><thead><tr><th scope="col">Use case</th>{case_head}</tr></thead><tbody>{"".join(case_rows)}</tbody></table></div>
  <p class="fine">Each cell has only about 50 questions, so a difference below about 15 points can be chance. The models were also measured on different question draws. Use this table to choose what to test, not to choose a winner.</p>
</section>
<section class="wrap block" id="prices">
  <h2>Best model for a price limit</h2>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Best model for each price limit</caption><thead><tr><th scope="col">Per 1,000 decisions</th>{"".join(f'<th scope="col">{esc(label)}</th>' for _, label, _ in DEC_SCALES)}</tr></thead><tbody>{budget_rows}</tbody></table></div>
  <ul class="fine">{"".join(f"<li>{n}</li>" for n in price_notes)}</ul>
</section>
<section class="wrap block" id="models">
  <h2>All models in the catalogs</h2>
  <div class="table-wrap"><table class="results overall"><caption class="sr-only">Decision models with prices and scores</caption><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>
  <p class="fine">A dash means that no result exists for this exact version. Calibration shows how well the probabilities match the real error rate: it matters when you act only above a threshold. Latency is shown only when JevBench called a hosted API. Some rows were measured on JevBench's own GPU, so the hosted version can behave differently. Click a header to sort.</p>
</section>
<section class="wrap block" id="method">
  <h2>How it is computed</h2>
  <ul class="fine">{"".join(f"<li>{esc(doc['method'][k])}</li>" for k in ("price", "match", "scales", "pareto", "value", "tasks", "disagreement"))}</ul>
  <h3>Sources and their terms</h3>
  <div class="table-wrap"><table class="mini"><caption class="sr-only">Sources and their terms</caption><thead><tr><th scope="col">Source</th><th scope="col">Release</th><th scope="col">Republishing</th><th scope="col">Note</th></tr></thead><tbody>{src_rows}</tbody></table></div>
  <p class="fine">{esc(doc["license"])}</p>
  <p class="fine">JevBench file: <code>{esc(src["jevbench"]["file"])}</code>, SHA-256 <code>{esc(src["jevbench"]["sha256"][:16])}</code>, read on {esc(doc["version"])}.</p>
</section>"""
    title = f"Decision model leaderboard: accuracy and price, {len(measured)} measured"
    start = by_id[doc["picks"]["value"]]["name"] if doc["picks"]["value"] else measured[0]["name"]
    desc = f"Which decision model to use for routing, ranking and moderation: {len(measured)} models by accuracy and price per 1,000 decisions. Start with {start}."
    picks = doc["picks"]
    og_picks = [("Start here", picks["value"], "decision_index"), ("Highest accuracy", picks["accuracy"]["decision_index"], "decision_index"), ("Lowest price", picks["cheapest"]["decision_index"], "decision_index")]
    og = og_card(
        "og/decisions.png", f'Decision models, {doc["version"]}', ["Which decision model to use,", "and what it costs"],
        f'{len(measured)} models with JevBench or Decision Index scores and API prices',
        [
            (label, clip_name(by_id[mid]["name"]), f'{by_id[mid]["scores"][key]:.1f} accuracy, {dec_price_text(by_id[mid])} per 1,000')
            for label, mid, key in og_picks if mid and by_id[mid]["scores"][key] is not None
        ],
        f'{ctx["host"]}/decisions/',
    )
    ds = dataset_ld(
        ctx, "Decision models: benchmarks and API prices", f'{doc["scope"]} {doc["method"]["scales"]}', "/decisions/", doc["version"],
        [(f"{API}/decisions.json", "application/json"), (f"{API}/decisions.csv", "text/csv"), (f"{API}/presets/decisions.json", "application/json")],
        ["Decision Index score", "JevBench intelligence", "JevBench calibration", "median latency", "USD per 1,000 decisions"],
        ["decision model", "classification API", "LLM routing", "JevBench", "Decision Index", "Pareto frontier"],
        "Published benchmark results are linked to catalog models by exact version and compared with list prices inside one table at a time.",
    )
    ds.pop("license")
    write_page(ctx, "/decisions/", title, desc, body, og, crumbs=[("Decision models", "/decisions/")], jsonld=[ds], lastmod=doc["version"])


def js_fixed(x, digits):
    """Rounds halves up, as toFixed in JavaScript does, so that the page and its script print the same number."""
    return str(Decimal(x).quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP))


def pick_money(x):
    if x is None:
        return "no price"
    return f"${int(js_fixed(x, 0)):,}" if x >= 100 else f"${js_fixed(x, 2)}" if x >= 0.1 or x == 0 else f"${js_fixed(x, 4)}"


PICK_COST = {"usd_per_solved": "per solved task", "usd_per_accepted_fix": "per accepted fix", "list_price": "per 1M in + 3M out"}


def pick_score(task, value):
    return js_fixed(value, 3 if task["unit"] == "f1" else 1) + ("%" if task["unit"] == "percent" else "")


def pick_margin(task, row):
    return "" if row["se"] is None else f' <span class="of">&plusmn;{1.96 * row["se"]:.1f}</span>'


def compare_table(doc, a, b):
    """The same markup as src/compare.mjs draws. A test compares the two."""
    names, rows = {}, []
    for t in doc["tasks"]:
        by_id = {r["id"]: r for r in t["rows"]}
        if a not in by_id or b not in by_id:
            continue
        x, y = by_id[a], by_id[b]
        names[a], names[b] = x["model"], y["model"]
        same = picks.tied(x, y)
        ahead = x if x["score"] > y["score"] else y
        text = "Unknown" if same is None else "Tie" if same else f'{ahead["model"]} is ahead'
        gap = pick_score(t, abs(float(js_fixed(x["score"] - y["score"], 4)))).replace("%", " points")
        if x["se"] is not None and y["se"] is not None:
            gap += f', margin {js_fixed(float(js_fixed(1.96 * math.hypot(x["se"], y["se"]), 2)), 1)}'

        def cell(r, win):
            return (
                f'<td class="{"win" if win else "text"}"><a href="{esc(r["source_url"])}">{pick_score(t, r["score"])}</a>'
                f'<span class="cmp-cost">{pick_money(r["cost_usd"])} {PICK_COST[t["cost_kind"]]}</span></td>'
            )

        rows.append(
            f'<tr><th scope="row">{esc(t["name"])}<span class="cmp-cost">{esc(t["benchmark"])}, {esc(t["measure"].lower())}</span></th>'
            f'{cell(x, same is False and ahead is x)}{cell(y, same is False and ahead is y)}'
            f'<td class="text"><b>{esc(text)}</b><span class="cmp-cost">difference {gap}</span></td></tr>'
        )
    if not rows:
        return '<p class="cmp-empty">No table on this site has results for both models. That is not a tie: the data to compare them is missing.</p>'
    return (
        f'<div class="table-wrap"><table class="h2h cmp"><thead><tr><th scope="col">Kind of work</th><th scope="col">{esc(names[a])}</th>'
        f'<th scope="col">{esc(names[b])}</th><th scope="col">Result</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


def pick_models(doc):
    out = {}
    for t in doc["tasks"]:
        for r in t["rows"]:
            out.setdefault(r["id"], r["model"])
    return sorted(out.items(), key=lambda x: x[1].lower())


def pick_link(ctx, row):
    return f'<a class="mname" href="{model_url(row["id"])}">{esc(row["model"])}</a>' if row["id"] in ctx["catalog"] else f'<span class="mname">{esc(row["model"])}</span>'


def pick_verdict(t):
    by_id = {r["id"]: r for r in t["rows"]}
    best = by_id[t["best"]]
    unit = PICK_COST[t["cost_kind"]]
    if t["status"] == "clear":
        return f'{best["model"]} is ahead of all {len(t["rows"]) - 1} other models by more than the error margin. It costs {pick_money(best["cost_usd"])} {unit}.'
    cheap = by_id[t["cheapest_tied"]] if t["cheapest_tied"] else None
    text = f'{len(t["tied"])} of {len(t["rows"])} models are within the error margin of the best score.'
    if cheap:
        text += f' The cheapest of them is {cheap["model"]}: {pick_money(cheap["cost_usd"])} {unit}.'
    return text


def pick_section(ctx, t):
    group = set(t["tied"])
    shown = [r for r in t["rows"] if r["id"] in group or r["id"] in t["cost_front"]]
    top = t["rows"][0]
    rows = []
    for r in shown:
        if r["id"] == t["best"]:
            tag, note = ("tag-front", "Best score")
        elif r["id"] in group:
            tag, note = ("tag-tie", "Tie")
        else:
            tag, note = ("", f'{pick_score(t, top["score"] - r["score"]).replace("%", " points")} lower, cheaper')
        cheap = ' <span class="tag tag-front">Lowest cost in the tie</span>' if r["id"] == t["cheapest_tied"] and t["status"] == "tie" else ""
        rows.append(
            f'<tr><th scope="row" class="text">{pick_link(ctx, r)}<span class="sub-sub">{esc(r["setup"] or "")}</span></th>'
            f'<td class="num"><a href="{esc(r["source_url"])}">{pick_score(t, r["score"])}</a>{pick_margin(t, r)}</td>'
            f'<td class="num">{pick_money(r["cost_usd"])}</td><td class="text"><span class="tag {tag}">{esc(note)}</span>{cheap}</td></tr>'
        )
    rest = len(t["rows"]) - len(shown)
    more = f' {rest} more models score lower and do not cost less than a better one; they are in <a href="{API}/picks.json">picks.json</a>.' if rest else ""
    if t["id"] == "coding-agent":
        more += ' <a href="/cost-per-task/">All models by cost per solved task</a>.'
    return f"""
<section class="wrap block" id="{t["id"]}" aria-labelledby="{t["id"]}-h">
  <h2 id="{t["id"]}-h">{esc(t["name"])}</h2>
  <p class="run-blurb">{esc(pick_verdict(t))}</p>
  <div class="table-wrap"><table class="results pick-table"><caption class="sr-only">{esc(t["name"])}: best, tied and cheaper models</caption>
  <thead><tr><th scope="col" class="text">Model</th><th scope="col" class="num">{esc(t["measure"])}</th><th scope="col" class="num">{esc(t["cost_label"])}</th><th scope="col" class="text">Against the best</th></tr></thead>
  <tbody>{"".join(rows)}</tbody></table></div>
  <p class="fine">{esc(t["hint"])}. Data: {esc(t["benchmark"])}, {len(t["rows"])} models.{more}</p>
  <p class="fine">Tie test: {esc(t["test"])} {esc(" ".join(t["caveats"][: -len(picks.COMMON)]))}</p>
</section>"""


def mcp_card(base):
    return f"""<div class="code-grid">
    <div class="code-card">
      <div class="code-head"><span>Claude Code</span><button type="button" class="copy" data-copy-from="snip-mcp-claude">Copy</button></div>
<pre id="snip-mcp-claude" tabindex="0"><code>claude mcp add --transport http llm-benches {esc(base)}/mcp</code></pre>
    </div>
    <div class="code-card">
      <div class="code-head"><span>Without MCP</span><button type="button" class="copy" data-copy-from="snip-picks">Copy</button></div>
<pre id="snip-picks" tabindex="0"><code>curl -s {esc(base)}{API}/picks.json | jq '.tasks[] | {{id, status, tied, cheapest_tied}}'</code></pre>
    </div>
  </div>"""


def pick_page(ctx, doc):
    ties = sum(1 for t in doc["tasks"] if t["status"] == "tie")
    gaps = "".join(
        f'<li><b>{esc(g["name"])}.</b> {esc(g["why"])}{f""" <a href="{g["see"]}">Open the page</a>""" if g.get("see") else ""}</li>' for g in doc["not_covered"]
    )
    body = f"""
<section class="hero wrap page-hero">
  <h1>Best model by kind of work, with ties</h1>
  <p class="lead">A leaderboard always has a first place, even when the data cannot tell the first model from the fifth. Here such models are marked as a tie, so you can take the cheapest one.</p>
  <ul class="pick-jump">{"".join(f'<li><a href="#{t["id"]}">{esc(t["name"])}</a></li>' for t in doc["tasks"])}</ul>
  <p class="fine">{esc(" ".join(picks.COMMON))} Data from {esc(doc["version"][:10])}.</p>
</section>
{"".join(pick_section(ctx, t) for t in doc["tasks"])}
<section class="wrap block" id="no-data" aria-labelledby="no-data-h">
  <h2 id="no-data-h">Where we have no answer</h2>
  <ul>{gaps}</ul>
</section>
<section class="wrap block" id="agents" aria-labelledby="agents-h">
  <h2 id="agents-h">Ask from your agent</h2>
  <p>The MCP server at <code>{esc(ctx["base"])}/mcp</code> gives the same answers. It has three tools: <code>list_tasks</code>, <code>pick_model</code> and <code>compare_models</code>. It needs no key and does not store what you ask.</p>
  {mcp_card(ctx["base"])}
</section>"""
    first = doc["tasks"][0]
    lead = next(r for r in first["rows"] if r["id"] == first["best"])
    desc = f"Which LLM is really best for coding agents, security fixes, science questions and chat. Models within the error margin are marked as ties, with the cheapest one named."
    og = og_card(
        "og/pick.png", f'Picks, {doc["version"][:10]}', ["Best model by job,", "with ties marked"], "When the data cannot separate two models, take the cheaper one",
        [(t["name"], f'{len(t["tied"])} models tied' if t["status"] == "tie" else clip_name(t["rows"][0]["model"], 18), "") for t in doc["tasks"][:3]], f'{ctx["host"]}/pick/',
    )
    ds = dataset_ld(ctx, "LLM picks by kind of work with statistical ties", desc, "/pick/", doc["version"][:10], [(f"{API}/picks.json", "application/json")],
                    ["score", "standard error", "statistical tie with the best score", "cost"], ["best LLM", "LLM comparison", "statistical tie", "LLM cost"], "95% interval of the difference between two scores")
    write_page(ctx, "/pick/", "Best LLM for coding, security, science and chat, with ties", desc, body, og, crumbs=[("Picks with ties", "/pick/")], jsonld=[ds], lastmod=doc["version"][:10])


def cost_chart(t):
    pts = [{**r, "name": r["model"]} for r in t["rows"] if r["cost_usd"]]
    W, H = 720, 400
    ml, mr, mt, mb = 52, 28, 18, 46
    lo, hi = min(p["cost_usd"] for p in pts) / 1.6, max(p["cost_usd"] for p in pts) * 1.6
    top = math.ceil(max(p["score"] for p in pts) / 20) * 20
    pw, ph = W - ml - mr, H - mt - mb

    def pos(p):
        return ml + (math.log10(p["cost_usd"]) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * pw, mt + ph - p["score"] / top * ph

    out = svg_open("cost-task", W, H, "Tasks solved against the bill per solved task")
    for y in range(0, top + 1, 20):
        yy = mt + ph - y / top * ph
        out.append(f'<line class="{"axis" if y == 0 else "grid"}" x1="{ml}" x2="{W - mr}" y1="{yy:.1f}" y2="{yy:.1f}"/><text class="tick" x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end">{y}%</text>')
    for tick in nice_log_ticks(lo, hi):
        xx = pos({"cost_usd": tick, "score": 0})[0]
        out.append(f'<line class="grid" x1="{xx:.1f}" x2="{xx:.1f}" y1="{mt}" y2="{mt + ph}"/><text class="tick" x="{xx:.1f}" y="{mt + ph + 18}" text-anchor="middle">{esc(fmt_tick(tick))}</text>')
    out.append(f'<text class="axis-label" x="{ml + pw / 2:.1f}" y="{H - 6}" text-anchor="middle">Bill per solved task, USD, log scale</text>')
    out.append(f'<text class="axis-label" x="14" y="{mt + ph / 2:.1f}" text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">Tasks solved</text>')
    front = [p for i in t["cost_front"] for p in pts if p["id"] == i]
    out.append('<polyline class="frontier" points="' + " ".join(f"{pos(p)[0]:.1f},{pos(p)[1]:.1f}" for p in front) + '"/>')
    strong = set(t["cost_front"])
    for p in sorted(pts, key=lambda p: p["id"] in strong):
        x, y = pos(p)
        out.append(f'<circle class="pt {"pt-front" if p["id"] in strong else "pt-dom"}" cx="{x:.1f}" cy="{y:.1f}" r="5"/>')
    near = {i for i in t["tied"] if i not in strong}
    out.extend(place_fit_labels(pts, strong | near, pos, (ml - 6, mt, W - 4, mt + ph), near, [[pos(p) for p in front]]))
    for p in pts:
        x, y = pos(p)
        aria = f'{p["model"]}: {p["score"]:.1f}% solved, {pick_money(p["cost_usd"])} per solved task'
        out.append(f'<circle class="hit" cx="{x:.1f}" cy="{y:.1f}" r="13" tabindex="0" role="img" aria-label="{esc(aria)}" {tip_attr(p["model"], [["Solved", f"""{p["score"]:.1f}%"""], ["Per solved task", pick_money(p["cost_usd"])], ["Setup", p["setup"] or ""]])}/>')
    out.append("</svg>")
    return "\n".join(out)


def cost_page(ctx, doc):
    t = next((t for t in doc["tasks"] if t["id"] == "coding-agent"), None)
    if not t:
        return
    by_id = {r["id"]: r for r in t["rows"]}
    rows = sorted((r for r in t["rows"] if r["cost_usd"]), key=lambda r: r["cost_usd"])
    front = [by_id[i] for i in t["cost_front"]]
    best, cheap_tie = by_id[t["best"]], by_id[t["cheapest_tied"]]
    trs = []
    for r in rows:
        tag = '<span class="tag tag-front">No cheaper model is better</span>' if r["id"] in t["cost_front"] else ""
        if r["id"] in t["tied"] and r is not best:
            tag += ' <span class="tag tag-tie">Tie with the best</span>'
        trs.append(
            f'<tr><th scope="row" class="text" data-v="{esc(r["model"].lower())}">{pick_link(ctx, r)}<span class="sub-sub">{esc(r["setup"] or "")}</span></th>'
            f'<td class="num" data-v="{r["cost_usd"]}">{pick_money(r["cost_usd"])}</td><td class="num" data-v="{r["score"]}"><a href="{esc(r["source_url"])}">{r["score"]:.1f}%</a>{pick_margin(t, r)}</td>'
            f'<td class="num" data-v="{r["cost_usd"] * r["solved"] / r["trials"]:.4f}">{pick_money(r["cost_usd"] * r["solved"] / r["trials"])}</td><td class="text">{tag}</td></tr>'
        )
    steps = "".join(
        f'<li><b>{esc(r["model"])}</b>: {pick_money(r["cost_usd"])} per solved task, {r["score"]:.1f}% solved</li>' for r in front
    )
    body = f"""
<section class="hero wrap page-hero">
  <h1>What one solved coding task costs</h1>
  <p class="lead">The price per token does not show what a job costs: models use different numbers of tokens and fail at different rates. This page divides the bill of a whole Terminal-Bench 4.1 run by the number of solved tasks.</p>
  <p>{esc(best["model"])} solves the most, {best["score"]:.1f}%, for {pick_money(best["cost_usd"])} per solved task. {esc(cheap_tie["model"])} is within the error margin of it and costs {pick_money(cheap_tie["cost_usd"])}. {esc(rows[0]["model"])} has the lowest bill, {pick_money(rows[0]["cost_usd"])}, and solves {rows[0]["score"]:.1f}%.</p>
</section>
<section class="wrap block" aria-labelledby="steps-h">
  <h2 id="steps-h">More money, more solved tasks</h2>
  <p>For each of these models, no cheaper model has a higher score. The order is from cheap to expensive. Small steps in the score may be noise.</p>
  <ol>{steps}</ol>
  <figure class="chart"><figcaption><span class="chart-title">Tasks solved against the bill per solved task</span></figcaption>{cost_chart(t)}</figure>
</section>
<section class="wrap block" id="table" aria-labelledby="table-h">
  <h2 id="table-h">All {len(rows)} models</h2>
  <div class="table-wrap"><table class="results pick-table"><caption class="sr-only">Models by bill per solved task</caption><thead><tr>
  <th scope="col" class="text"><button type="button" class="sort" data-type="text">Model</button></th><th scope="col" class="num"><button type="button" class="sort" data-type="num">Per solved task</button></th>
  <th scope="col" class="num"><button type="button" class="sort" data-type="num">Solved</button></th><th scope="col" class="num"><button type="button" class="sort" data-type="num">Per attempt</button></th><th scope="col" class="text">Note</th>
  </tr></thead><tbody>{"".join(trs)}</tbody></table></div>
  <p class="fine">Click a header to sort. The bills are the run costs that the Terminal-Bench leaderboard publishes; each score links to it. For each model the table has its best result.</p>
</section>
<section class="wrap block" id="limits" aria-labelledby="limits-h">
  <h2 id="limits-h">How to read the numbers</h2>
  <ul>{"".join(f"<li>{esc(c)}</li>" for c in t["caveats"])}<li>These are hard terminal tasks with long sessions. A small edit in your repository costs much less. Use the ratio between two models, not the amount.</li></ul>
  <p>For everyday sessions, <a href="/roles/">Agent roles</a> has the cost per task with token counts from real use. Data: <a href="{API}/picks.json">picks.json</a>.</p>
</section>"""
    desc = f"Bill per solved task for {len(rows)} LLMs on Terminal-Bench 4.1, from {pick_money(rows[0]['cost_usd'])} to {pick_money(rows[-1]['cost_usd'])}. Shows which cheaper models match the best one."
    og = og_card(
        "og/cost-per-task.png", "Terminal-Bench 4.1", ["What one solved", "coding task costs"], "The bill of the whole run, divided by the solved tasks",
        [(clip_name(r["model"]), pick_money(r["cost_usd"]), f'{r["score"]:.1f}% solved') for r in (rows[0], cheap_tie, best)], f'{ctx["host"]}/cost-per-task/',
    )
    ds = dataset_ld(ctx, "LLM cost per solved coding task", desc, "/cost-per-task/", doc["version"][:10], [(f"{API}/picks.json", "application/json")],
                    ["bill per solved task USD", "tasks solved percent"], ["LLM cost per task", "Terminal-Bench 4.1", "coding agent cost"], "Published run cost divided by the number of solved tasks")
    write_page(ctx, "/cost-per-task/", f"LLM cost per task: {len(rows)} models on Terminal-Bench 4.1", desc, body, og, crumbs=[("Cost per task", "/cost-per-task/")], jsonld=[ds], lastmod=doc["version"][:10])


def opencode_go_page(ctx, subs_doc):
    plans = {x["plan_key"]: x for x in subs_doc["subscriptions"] if x["provider"] == "opencode-go"}
    if not {"go", "go-plus", "go-teams"} <= set(plans):
        return
    go, plus, teams = plans["go"], plans["go-plus"], plans["go-teams"]
    limits = {k: {m["model"]: m for m in p["models"]} for k, p in plans.items()}
    five, week = go["included"]["five_hour_fraction"], go["included"]["weekly_fraction"]
    day = (subs_doc.get("generated_at") or "")[:10]
    models = sorted(go["models"], key=lambda m: (-m["direct_multiple"], -m["monthly_allowance_usd"], m["name"].lower()))
    rows = []
    for m in models:
        cap = m["monthly_allowance_usd"]
        up, team = (limits[k].get(m["model"], {}).get("monthly_allowance_usd") for k in ("go-plus", "go-teams"))
        rows.append(
            f'<tr><th scope="row" class="text" data-v="{esc(m["name"].lower())}"><span class="mname">{esc(m["name"])}</span><span class="sub-sub"><code>opencode-go/{esc(m["model"])}</code></span></th>'
            f'<td class="num" data-v="{cap}">${cap:g}</td><td class="num" data-v="{cap * week}">${cap * week:g}</td><td class="num" data-v="{cap * five}">${cap * five:g}</td>'
            f'<td class="num" data-v="{up or 0}">{f"${up:g}" if up else "-"}</td><td class="num" data-v="{team or 0}">{f"${team:g}" if team else "-"}</td>'
            f'<td class="num" data-v="{m["direct_multiple"]}">{fmt_multiple(m["direct_multiple"])}</td></tr>'
        )
    good = [m for m in models if m["direct_multiple"] >= 2]
    loss = [m for m in models if m["direct_multiple"] < 1 and not m["model"].endswith("-fast")]
    top = models[0]
    ratio = [limits["go-plus"][m["model"]]["monthly_allowance_usd"] / m["monthly_allowance_usd"] for m in models if m["model"] in limits["go-plus"]]
    better = sum(1 for r in ratio if r > 4)
    worse = sum(1 for r in ratio if r < 4)
    faq = [
        ("Does each model have its own limit?", "No. All paid models take from one allowance, so a change of model does not give you a new limit. The number in the table is for a month with that model alone. The same dollar of usage takes 6 times more of the allowance on a model with a $10 limit than on a model with a $60 limit."),
        ("What are the 5-hour and weekly limits?", f"The 5-hour limit is {five:.0%} of the monthly allowance. The window starts with your first request. The weekly limit is {week:.0%} and resets on Monday at 00:00 UTC."),
        ("What happens at the limit?", "Free models continue to work. You can also turn on Use balance, and OpenCode then takes the money from your prepaid balance. On Go Teams this option starts turned on."),
        ("Is Go Plus better value than Go?", f"Go Plus costs 4 times as much. Of the {len(ratio)} models in both plans, {better} get more than 4 times the limit, {worse} get less, and {len(ratio) - better - worse} get exactly 4 times. Take Go Plus when you reach the limits of Go, not for a lower price per token."),
    ]
    body = f"""
<section class="hero wrap page-hero">
  <p class="crumbs"><a href="/">llm-benches</a> / <a href="/subscriptions/">Subscriptions</a> / OpenCode Go</p>
  <p class="eyebrow">Limits checked {esc(day)}</p>
  <h1>OpenCode Go limits per model</h1>
  <p class="lead">OpenCode Go costs ${go["price_usd"]:g} a month. How much you get for it depends on the model: from ${min(m["monthly_allowance_usd"] for m in models):g} to ${max(m["monthly_allowance_usd"] for m in models):g} of usage.</p>
  <p>{esc(top["name"])} gives the most: ${top["monthly_allowance_usd"]:g} of usage, {fmt_multiple(top["direct_multiple"])} the price of the plan. For {len(good)} of {len(models)} paid models the plan is worth at least twice its price. For {len(loss)} models it is cheaper to pay another provider directly: {esc(", ".join(m["name"] for m in loss))}.</p>
</section>
<section class="wrap block" id="limits" aria-labelledby="limits-h">
  <h2 id="limits-h">Limits in dollars of usage</h2>
  <div class="table-wrap"><table class="results pick-table"><caption class="sr-only">OpenCode Go usage limits per model</caption><thead><tr>
  <th scope="col" class="text"><button type="button" class="sort" data-type="text">Model</button></th><th scope="col" class="num"><button type="button" class="sort" data-type="num">Go, month</button></th>
  <th scope="col" class="num"><button type="button" class="sort" data-type="num">Go, week</button></th><th scope="col" class="num"><button type="button" class="sort" data-type="num">Go, 5 hours</button></th>
  <th scope="col" class="num"><button type="button" class="sort" data-type="num">Go Plus, month</button></th><th scope="col" class="num"><button type="button" class="sort" data-type="num">Go Teams, month</button></th>
  <th scope="col" class="num"><button type="button" class="sort" data-type="num">Go value</button></th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>
  <p class="fine">Click a header to sort. The limits are counted at the token prices of OpenCode. Go value is the monthly limit at the lowest direct price we found for the same model, divided by ${go["price_usd"]:g}. It assumes that you use the whole limit on that one model. For a Fast version, the direct price is the one for normal speed. Free models are not in the table. Go Plus costs ${plus["price_usd"]:g} a month and Go Teams ${teams["price_usd"]:g} per member a month.</p>
</section>
<section class="wrap block" id="rules" aria-labelledby="rules-h">
  <h2 id="rules-h">How the limits work</h2>
  {"".join(f'<h3>{esc(q)}</h3><p>{esc(a)}</p>' for q, a in faq)}
  <p class="fine">Sources: <a href="https://opencode.ai/docs/go/" rel="noopener">OpenCode Go documentation</a> and the <a href="https://opencode.ai/inference/go/v1/models" rel="noopener">model list</a> with the limits. This site is not connected with OpenCode. Compare with <a href="/subscriptions/">other coding plans</a>, or see <a href="/roles/">which model to use for each OpenCode role</a>. Data: <a href="{API}/subscriptions.json">subscriptions.json</a>.</p>
</section>"""
    faq_ld = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq]}
    desc = f"OpenCode Go limits for {len(models)} models per month, week and 5 hours, next to Go Plus and Go Teams, and what each limit is worth at direct API prices."
    og = og_card(
        "og/opencode-go.png", f"OpenCode Go, {day}", ["OpenCode Go limits", "per model"], f'What ${go["price_usd"]:g} a month buys, in dollars of usage',
        [(clip_name(m["name"]), f'${m["monthly_allowance_usd"]:g}', "a month") for m in (models[0], models[len(models) // 4], models[-1])], f'{ctx["host"]}/subscriptions/opencode-go/',
    )
    write_page(ctx, "/subscriptions/opencode-go/", "OpenCode Go limits per model and what they are worth", desc, body, og, crumbs=[("Subscriptions", "/subscriptions/"), ("OpenCode Go", "/subscriptions/opencode-go/")], jsonld=[faq_ld], lastmod=day)


def catalog_pages(ctx, benches, primary_payload, archives):
    base = ctx["base"]
    api_base = base + API
    stats = [bench_stats(b) for b in benches]
    models_total = len({n for b in benches for n in bench_model_names(b)})
    calls_total = sum(s["calls"] for s in stats)
    spend_total = sum(s["spend"] for s in stats)
    cards = []
    for bench, st in zip(benches, stats):
        bid = bench["id"]
        if is_bbeh(bench):
            best = max((r for a in bench["arms"] for r in a["final"]), key=lambda r: (r["correct"], -r["usd"]))
            best_arm = next(a for a in bench["arms"] if any(r is best for r in a["final"]))
            cheap = min((r for a in bench["arms"] for r in a["final"]), key=lambda r: (r["usd"], -r["correct"]))
            cheap_arm = next(a for a in bench["arms"] if any(r is cheap for r in a["final"]))
            lead_html = (
                f'<p class="bench-result">{esc(best_arm["label"])} configuration <code>{esc(best["name"])}</code> has the most correct answers on 100 tasks: '
                f'{best["correct"]}/100 at an estimated {esc(fmt_usd(best["usd"]))}. The cheapest finalist is {esc(cheap_arm["id"])} '
                f'<code>{esc(cheap["name"])}</code> with {cheap["correct"]}/100 at {esc(fmt_usd(cheap["usd"]))}.</p>'
            )
            tag = f'{st["models"]} versions'
            stat_html = f"""
    <div><dt>Models</dt><dd>{st["models"]}</dd></div>
    <div><dt>Tasks</dt><dd>{st["tasks"]}</dd></div>
    <div><dt>Configurations</dt><dd>{st["configs"]}</dd></div>
    <div><dt>Estimated cost</dt><dd>{esc(fmt_usd(st["spend"]))}</dd></div>"""
        else:
            arm0 = bench["arms"][0]
            lead = arm0["roles"].get("quality")
            lead_html = ""
            if lead:
                lead_name = f'<a href="/models/{esc(lead["id"])}/"><b>{esc(lead["name"])}</b></a>' if lead["id"] in ctx["catalog"] else f'<b>{esc(lead["name"])}</b>'
                lead_html = (
                    f'<p class="bench-result">{lead_name} has the highest F1 in {esc(arm0["label"])}: '
                    f'F1 {fmt_f(f1(lead))}, {esc(fmt_usd(lead["derived"]["cost_per_accepted_fix_usd"]))} per accepted fix.</p>'
                )
            run_word = "run" if st["runs"] == 1 else "runs"
            tag = f'{st["runs"]} {run_word}'
            stat_html = f"""
    <div><dt>Models</dt><dd>{st["models"]}</dd></div>
    <div><dt>Cases</dt><dd>{st["cases"]}<span class="of"> / {st["classes"]} classes</span></dd></div>
    <div><dt>Graded calls</dt><dd>{st["calls"]:,}</dd></div>
    <div><dt>Provider-billed</dt><dd>{esc(fmt_usd(st["spend"]))}</dd></div>"""
        cards.append(f"""
<article class="bench-card">
  <div class="bench-card-head">
    <div>
      <p class="eyebrow">{esc(bench["date"])}, version id <code>{esc(bid)}</code></p>
      <h2><a href="/benchmarks/{bid}/">{esc(bench["title"])}</a></h2>
    </div>
    <span class="tag tag-front">{esc(tag)}</span>
  </div>
  <p class="bench-summary">{esc(bench["summary"])}</p>
  <dl class="bench-stats">{stat_html}
  </dl>
  {lead_html}
  <div class="bench-links">
    <a class="btn btn-primary" href="/benchmarks/{bid}/">Open benchmark</a>
    <a class="btn" href="/benchmarks/{bid}/#results">Results</a>
    <a class="btn" href="/api/v1/benchmarks/{bid}.json">JSON data</a>
  </div>
</article>""")

    study_list = ctx.get("studies") or []
    study_cards = ""
    if study_list:
        items = "".join(
            f'<a class="tool-card" href="/studies/{esc(s["id"])}/"><div class="tool-card-head"><h3>{esc(s["title"])}</h3>'
            f'<span class="tag">{esc(s["date"])}</span></div><p>{esc(s["summary"])}</p></a>'
            for s in study_list
        )
        study_cards = f"""<section class="wrap block" id="studies" aria-labelledby="studies-h">
  <div class="section-head">
    <h2 id="studies-h">Studies</h2>
    <p class="section-note">Experiments with one model under different setups. They do not rank models.</p>
  </div>
  <div class="tool-grid">{items}</div>
</section>"""
    api_rows = [
        endpoint_row(f"{api_base}/index.json", "GET /api/v1/index.json", "Benchmarks and endpoints"),
        endpoint_row(f"{api_base}/picks.json", "GET /api/v1/picks.json", "Best, tied and cheapest models per kind of work, with error margins and costs"),
        endpoint_row(f"{api_base}/overall.json", "GET /api/v1/overall.json", "Cross-benchmark index with per-family scores, prices and Pareto frontiers"),
        endpoint_row(f"{api_base}/overall.csv", "GET /api/v1/overall.csv", "The same index as CSV"),
        endpoint_row(f"{api_base}/presets/roles.json", "GET /api/v1/presets/roles.json", "Model roles for coding agents from the overall index, quality and value profiles"),
        endpoint_row(f"{api_base}/fit.json", "GET /api/v1/fit.json", "Model roles, Pareto sets and intelligence vs cost per task from the modelfit catalog"),
        endpoint_row(f"{api_base}/subscriptions.json", "GET /api/v1/subscriptions.json", "AI subscription value ranking: included credits and allowances vs direct API prices"),
        endpoint_row(f"{api_base}/decisions.json", "GET /api/v1/decisions.json", "Decision models: benchmark scores, API prices, Pareto lines and picks per task and price limit"),
        endpoint_row(f"{api_base}/decisions.csv", "GET /api/v1/decisions.csv", "The same models as CSV, one row per model"),
        endpoint_row(f"{api_base}/presets/decisions.json", "GET /api/v1/presets/decisions.json", "Which decision model to call for a task, need or price limit, with its id on each gateway"),
        endpoint_row(f"{api_base}/providers.json", "GET /api/v1/providers.json", "Pareto model sets and role picks for every provider, with live credits, quotas and promos"),
        endpoint_row("/cli/llm-benches.mjs", "GET /cli/llm-benches.mjs", "Client that writes those roles into omp or opencode configs, with a diff and a backup"),
        endpoint_row(f"{api_base}/presets/omp-model-roles.yml", "GET /api/v1/presets/omp-model-roles.yml", "omp <code>modelRoles</code>, ready to merge into config.yml"),
        endpoint_row(f"{api_base}/presets/opencode.json", "GET /api/v1/presets/opencode.json", "opencode config with model and plan agent"),
        endpoint_row(f"{api_base}/models.json", "GET /api/v1/models.json", "One flat row per run and model for the first benchmark"),
        endpoint_row(f"{api_base}/models.csv", "GET /api/v1/models.csv", "The same rows as CSV"),
        endpoint_row(f"{api_base}/pareto.json", "GET /api/v1/pareto.json", "Cost-F1 Pareto frontier per run for the first benchmark"),
        endpoint_row(f"{api_base}/recommend.json", "GET /api/v1/recommend.json", "Picks per run and role for the first benchmark"),
        endpoint_row(f"{api_base}/pairs.json", "GET /api/v1/pairs.json", "Pairwise F1 tests for the first benchmark"),
    ]
    for s in ctx.get("studies") or []:
        api_rows.append(endpoint_row(f"{api_base}/studies/{s['id']}.json", f"GET /api/v1/studies/{s['id']}.json", f'Study: {esc(s["title"])}'))
        sarch = (ctx.get("study_archives") or {}).get(s["id"])
        if sarch:
            api_rows.append(endpoint_row(f"{base}/archive/{sarch}", f"GET /archive/{sarch}", f'Study: {esc(s["title"])}: frozen at publication, cite this file'))
    for bench in benches:
        bid = bench["id"]
        api_rows.append(endpoint_row(f"{api_base}/benchmarks/{bid}.json", f"GET /api/v1/benchmarks/{bid}.json", f'{esc(bench["title"])}: full aggregate data'))
        api_rows.append(endpoint_row(f"{base}/archive/{archives[bid]}", f"GET /archive/{archives[bid]}", f'{esc(bench["title"])}: frozen at publication, cite this file'))
        api_rows.append(endpoint_row(f"{api_base}/benchmarks/{bid}/models.json", f"GET /api/v1/benchmarks/{bid}/models.json", f'{esc(bench["title"])}: one flat row per run and model'))
    api_rows.extend([
        endpoint_row(f"{api_base}/models/{{id}}.json", "GET /api/v1/models/{id}.json", "One model: every run, rank and its head-to-head verdicts"),
        endpoint_row(f"{api_base}/badges/{{id}}.json", "GET /api/v1/badges/{id}.json", "Shields.io endpoint for a README badge; SVG at <code>/badges/{id}.svg</code>"),
    ])
    omp_yaml, opencode_json = render_presets(primary_payload["recommend.json"])
    jq_snip = (
        f"curl -s {api_base}/pareto.json \\\n"
        "  | jq -r '.runs.main | map(select(.f1 &gt;= 0.3)) | min_by(.cost_per_1k_tasks_usd) | .openrouter'"
    )
    cli_snip = (
        f"curl -fsSLO {esc(base)}/cli/llm-benches.mjs\n"
        "node llm-benches.mjs diff --agent omp\n"
        "node llm-benches.mjs apply --agent omp --profile value --yes"
    )
    updated = max(bench_day(b) for b in benches)
    body = f"""
<section class="hero wrap page-hero">
  <h1>Benchmarks we run ourselves</h1>
  <p class="lead">Each benchmark gives models tasks and grades the answers with local code. No LLM judge is used. Costs are what the provider billed; where no bill exists, the cost is an estimate and is marked as one.</p>
  <dl class="stats">
    <div><dt>Benchmarks</dt><dd>{len(benches)}</dd></div>
    <div><dt>Models tested</dt><dd>{models_total}</dd></div>
    <div><dt>Graded calls</dt><dd>{calls_total:,}</dd></div>
    <div><dt>Spend (billed + est.)</dt><dd>{esc(fmt_usd(spend_total))}</dd></div>
  </dl>
</section>
<section class="wrap block" id="benchmarks" aria-labelledby="benchmarks-h">
  <div class="section-head">
    <h2 id="benchmarks-h">Benchmarks</h2>
    <p class="section-note">Runs inside one benchmark use different test code versions. Compare models within one run.</p>
  </div>
  <div class="bench-list">{"".join(cards)}</div>
</section>
{study_cards}"""
    og = og_card(
        "og/benchmarks.png", "Our benchmarks", ["Graded by code,", "not by another LLM"], "Own runs with false alarms, intervals and billed cost",
        [("Benchmarks", str(len(benches))), ("Models", str(models_total)), ("Graded calls", f"{calls_total:,}"), ("Spend", fmt_usd(spend_total))], f'{ctx["host"]}/benchmarks/',
    )
    desc = f"{len(benches)} LLM benchmarks graded by local code, without an LLM judge: {models_total} models, {calls_total:,} graded calls, false alarms and cost per result."
    page_ld = {
        "@context": "https://schema.org", "@type": "CollectionPage", "name": "LLM benchmarks graded by code", "description": desc, "url": base + "/benchmarks/",
        "mainEntity": {"@type": "ItemList", "numberOfItems": len(benches), "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": b["title"], "url": f'{base}/benchmarks/{b["id"]}/'} for i, b in enumerate(benches)
        ]},
    }
    write_page(ctx, "/benchmarks/", "LLM benchmarks graded by code, not by another LLM", desc, body, og, crumbs=[("Benchmarks", "/benchmarks/")], jsonld=[page_ld], lastmod=updated)

    body = f"""
<section class="hero wrap page-hero">
  <h1>API and data files</h1>
  <p class="lead">Every number on this site is a static JSON or CSV file. No key, no rate limit, open CORS. The MCP server reads the same files. Our own benchmark data is CC BY 4.0; third-party scores keep the terms of their publishers.</p>
  <p>For programs and agents: <a href="/api/v1/openapi.json">OpenAPI description</a>, <a href="/llms.txt">llms.txt</a>, and a Markdown copy of every page: replace the last slash of its address with <code>.md</code>.</p>
</section>
<section class="wrap block" id="mcp" aria-labelledby="mcp-h">
  <h2 id="mcp-h">MCP server</h2>
  <p>Add <code>{esc(base)}/mcp</code> to an MCP client, and your agent can ask which model to use. No key. Tools: <code>list_tasks</code>, <code>pick_model</code>, <code>compare_models</code>. An answer is <code>clear</code>, <code>tie</code> or <code>not_enough_data</code>. We count calls and do not store arguments.</p>
  {mcp_card(base)}
</section>
<section class="wrap block" id="recipes" aria-labelledby="recipes-h">
  <h2 id="recipes-h">Ready to copy</h2>
  <div class="code-grid">
    <div class="code-card">
      <div class="code-head"><span>Cheapest frontier model above F1 0.3</span><button type="button" class="copy" data-copy-from="snip-jq">Copy</button></div>
<pre id="snip-jq" tabindex="0"><code>{jq_snip}</code></pre>
    </div>
    <div class="code-card">
      <div class="code-head"><span>Write model roles into omp or opencode</span><button type="button" class="copy" data-copy-from="snip-cli">Copy</button></div>
<pre id="snip-cli" tabindex="0"><code>{cli_snip}</code></pre>
    </div>
    <div class="code-card">
      <div class="code-head"><span>omp: <code>modelRoles</code></span><button type="button" class="copy" data-copy-from="snip-omp">Copy</button></div>
<pre id="snip-omp" tabindex="0"><code>{omp_yaml}</code></pre>
    </div>
    <div class="code-card">
      <div class="code-head"><span>opencode: <code>opencode.json</code></span><button type="button" class="copy" data-copy-from="snip-oc">Copy</button></div>
<pre id="snip-oc" tabindex="0"><code>{opencode_json}</code></pre>
    </div>
  </div>
  <p class="fine">{esc(SCOPE)} The two config files above take default, impl and smol from the main run and slow and plan from the premium run. Test the picks on your own workload before you use them.</p>
</section>
<section class="wrap block" id="api" aria-labelledby="api-h">
  <h2 id="api-h">All endpoints</h2>
  <p>The global models, pareto, recommend and pairs files contain the security fix benchmark. Each benchmark also has its own files.</p>
  <div class="endpoints">{"".join(api_rows)}</div>
</section>"""
    og = og_card(
        "og/data.png", "Data", ["Every number", "as JSON or CSV"], "Static files, open CORS, no key",
        [("Endpoints", str(len(api_rows))), ("Own data", "CC BY 4.0"), ("Code", "MIT")], f'{ctx["host"]}/data/',
    )
    write_page(
        ctx, "/data/", "LLM benchmark API: scores, prices and picks as JSON and CSV",
        "Free LLM benchmark data without a key: model rankings, prices, picks per job, subscriptions and raw results as static JSON and CSV, with an OpenAPI file.",
        body, og, crumbs=[("API and files", "/data/")], lastmod=ctx["data_version"],
    )


def job_rows(ctx, roles, dec, subs_doc):
    """Rows of the home page board: what to use for a job, and what to use when the price matters."""
    rows = []

    def ranked(c, index):
        cost = f'${c["usd_per_solved"]:.2f} per solved task' if c.get("usd_per_solved") else f'{fmt_price(c["price_blended_usd"])} per 1M tokens in + 3M out'
        return {"id": c["id"], "name": c["model"], "score": c["index"][index], "unit": f"{index} index", "cost": cost, "slug": c["openrouter"], "href": model_url(c["id"]) if c["id"] in ctx["catalog"] else None}

    if roles:
        ranks = roles["rankings"]
        for job, hint, best, value, index in (
            ("Write code", "Agents that edit a repository", "coding", "coding_value", "coding"),
            ("Think hard", "Planning, analysis, difficult questions", "reasoning", "reasoning_value", "overall"),
            ("Run cheap steps", "Search, extraction, simple edits", None, "cheap", "coding"),
        ):
            top = ranked(ranks[best]["candidates"][0], index) if best else None
            low = [ranked(c, index) for c in ranks[value]["candidates"]]
            rows.append({"job": job, "hint": hint, "best": top, "value": low[0], "next": low[1] if len(low) > 1 else None, "why": ("/overall/", "Full ranking")})
    if dec:
        by_id = {m["id"]: m for m in dec["models"]}

        def decider(mid):
            m = by_id[mid]
            return {"id": mid, "name": m["name"], "score": m["scores"]["decision_index"], "unit": "Decision Index", "cost": f"{dec_price_text(m)} per 1,000 decisions", "slug": None, "href": None}

        picks = dec["picks"]
        if picks.get("value") and picks["accuracy"].get("decision_index"):
            rows.append({
                "job": "Route and classify", "hint": "Pick one of the given options", "best": decider(picks["accuracy"]["decision_index"]),
                "value": decider(picks["value"]), "next": None, "why": ("/decisions/", "All decision models"),
            })
    if subs_doc and subs_doc.get("subscriptions"):
        plans = [
            {"id": x["id"], "name": subscription_label(x), "score": None, "unit": "", "cost": f'{fmt_multiple(x.get("best_direct_multiple"))} its ${x.get("price_usd", 0):g} price in usage', "slug": None, "href": None}
            for x in subs_doc["subscriptions"][:2]
        ]
        rows.append({
            "job": "Pay a flat fee", "hint": f'{len(subs_doc["subscriptions"])} coding plans we track; not every vendor is covered', "best": None,
            "value": plans[0], "next": plans[1] if len(plans) > 1 else None, "why": ("/subscriptions/", "All plans"),
        })
    return rows


def job_pick(p):
    name = f'<a href="{esc(p["href"])}">{esc(p["name"])}</a>' if p["href"] else esc(p["name"])
    tape = ""
    if p["score"] is not None:
        tape = f'<span class="tape" style="--v:{p["score"]:.1f}" aria-hidden="true"></span><span class="pick-line"><b>{p["score"]:.1f}</b> {esc(p["unit"])}</span>'
    slug = f'<span class="pick-line"><code>{esc(p["slug"])}</code></span>' if p["slug"] else ""
    return f'<strong class="job-model">{name}</strong>{tape}<span class="pick-line">{esc(p["cost"])}</span>{slug}'


def job_table(rows):
    out = []
    for x in rows:
        value = x["value"]
        if x["best"] and x["best"]["id"] == value["id"]:
            cell = '<span class="pick-line">The same model. No cheaper one has an index of 70 or more.</span>'
        else:
            cell = job_pick(value)
            if not x["best"] and x["next"]:
                cell += f'<span class="pick-line">Next: {esc(x["next"]["name"])}, {esc(x["next"]["cost"])}</span>'
        best = job_pick(x["best"]) if x["best"] else '<span class="pick-line">Chosen by price only</span>'
        out.append(
            f'<tr><th scope="row"><span class="job-name">{esc(x["job"])}</span><span class="job-hint">{esc(x["hint"])}</span>'
            f'<a class="job-why" href="{x["why"][0]}">{esc(x["why"][1])}</a></th><td data-label="Best result">{best}</td><td data-label="Best for the money">{cell}</td></tr>'
        )
    return (
        '<table class="jobs"><caption class="sr-only">Which model to use for each job</caption>'
        '<thead><tr><th scope="col">Job</th><th scope="col">Best result</th><th scope="col">Best for the money</th></tr></thead>'
        f'<tbody>{"".join(out)}</tbody></table>'
    )


def home_page(ctx, benches, roles, ov, subs_doc, dec):
    base = ctx["base"]
    version = ov["version"] or ctx["data_version"]
    day = datetime.strptime(version[:10], "%Y-%m-%d")
    month = day.strftime("%B %Y")
    rows = job_rows(ctx, roles, dec, subs_doc)
    first = rows[0]["best"] if rows else None
    scored = sum(1 for m in ov["models"] if m["indexes"]["overall"]["score"] is not None)
    scored_coding = sum(1 for m in ov["models"] if m["indexes"]["coding"]["score"] is not None)
    leaders = sorted((m for m in ov["models"] if m["indexes"]["overall"]["score"] is not None), key=lambda m: -m["indexes"]["overall"]["score"])[:5]
    absent = [m["model"] for m in leaders if m["indexes"]["coding"]["score"] is None]
    missing = f", without {esc(', '.join(absent[:-1]) + ' and ' * (len(absent) > 1) + absent[-1])}, because too few coding results are public for them" if absent else ""
    own = "".join(
        f'<li><a href="/benchmarks/{esc(b["id"])}/">{esc(b["title"])}</a><span>{esc(clip_text(b["summary"], 190))}</span></li>' for b in benches
    ) + "".join(
        f'<li><a href="/studies/{esc(x["id"])}/">{esc(x["title"])}</a><span>{esc(clip_text(x["summary"], 190))}</span></li>' for x in ctx["studies"]
    )
    body = f"""
<section class="mat">
  <div class="wrap">
    <h1>Which model should I use?</h1>
    <p class="lead">Find your job in the table. Scores and prices are from {day.day} {month}.</p>
    {job_table(rows)}
    <p class="mat-note">Best for the money means the lowest cost with an index of 70 or more, or 50 or more for cheap steps. The overall index covers {scored} models. The coding index covers {scored_coding}{missing}.</p>
    <p class="mat-note">Both indexes are average percentiles across public leaderboards and our own runs. They have no error interval, so treat a gap of a few points as a tie and test both models on your own work. <a href="/overall/#method">How the index is built</a>. Where the data has error margins, <a href="/pick/">Ties</a> shows which models it cannot separate.</p>
  </div>
</section>
<section class="wrap block" id="benchmarks" aria-labelledby="own-h">
  <h2 id="own-h">What we measure ourselves</h2>
  <p>Local code grades every answer, not another LLM. False alarms count against a model, and cost is what the provider billed where a bill exists.</p>
  <ul class="own-list">{own}</ul>
</section>
<section class="wrap block" id="api" aria-labelledby="api-h">
  <h2 id="api-h">Give the answer to your agent</h2>
  <p>The first three jobs are also in one JSON file, with five candidates each. No key is needed.</p>
  <div class="code-card">
    <div class="code-head"><span>Best coding model right now</span><button type="button" class="copy" data-copy-from="snip-pick">Copy</button></div>
<pre id="snip-pick" tabindex="0"><code>curl -s {esc(base)}{API}/presets/roles.json | jq -r '.rankings.coding.candidates[0].openrouter'</code></pre>
  </div>
  <p>The <a href="/data/#mcp">MCP server</a> lets an agent ask the same question and says when models are tied. <a href="/data/">All endpoints, CSV files and the command-line client</a></p>
</section>
<section class="support wrap block" id="support" aria-labelledby="support-h">
  <h2 id="support-h">Support the benchmarks</h2>
  {render_donate(ctx["site"])}
</section>"""
    title = f"Which LLM should I use? Best models by job, {month}"
    desc = "Best LLM for coding, hard reasoning, cheap agent steps, classification and flat-fee plans, with scores and real prices."
    if first:
        desc = f"{first['name']} is the top pick for coding. " + desc
    og = og_card(
        "og/home.png", month, ["Which model", "should I use?"], "One pick per job, with the score and the price",
        [(x["job"], clip_name((x["best"] or x["value"])["name"]), (x["best"] or x["value"])["cost"].replace(" in + 3M out", "")) for x in rows[:3]], ctx["host"],
    )
    site_ld = {"@context": "https://schema.org", "@type": "WebSite", "name": ctx["site"]["title"], "url": base + "/", "description": desc}
    write_page(ctx, "/", title, desc, body, og, jsonld=[site_ld], lastmod=ctx["data_version"])


OPENAPI_NOTES = {
    "index": "Benchmarks, studies, frozen versions and all endpoints",
    "picks": "Best, tied and cheapest models per kind of work, with the kinds of work that have no data",
    "overall": "Cross-benchmark index with scores, prices and Pareto frontiers",
    "roles": "Which model to use per job: five candidates per ranking",
    "decision_presets": "Which decision model to call for a task, need or price limit",
    "subscriptions": "AI coding plans ranked by included usage",
}


def openapi_doc(ctx, endpoints):
    """OpenAPI description of the static files, made from the endpoints listed in index.json."""
    base = ctx["base"]
    paths = {}
    for name, url in sorted({"index": f"{base}{API}/index.json", **endpoints}.items()):
        if not isinstance(url, str) or not url.startswith(base + API):
            continue
        path = url[len(base):]
        kind = "text/csv" if path.endswith(".csv") else "text/plain" if path.endswith(".yml") else "application/json"
        op = {
            "operationId": name, "summary": OPENAPI_NOTES.get(name, name.replace("_", " ").capitalize()),
            "responses": {"200": {"description": "OK", "content": {kind: {"schema": {"type": "object"} if kind == "application/json" else {"type": "string"}}}}},
        }
        params = re.findall(r"{(\w+)}", path)
        if params:
            op["parameters"] = [{"name": x, "in": "path", "required": True, "schema": {"type": "string"}} for x in params]
            op["responses"]["404"] = {"description": "No such item"}
        paths[path] = {"get": op}
    return {
        "openapi": "3.1.0",
        "info": {
            "title": f'{ctx["site"]["title"]} API', "version": str(SCHEMA),
            "description": "Static LLM benchmark data. No key. Own data is CC BY 4.0; third-party scores keep the terms of their publishers.",
        },
        "servers": [{"url": base}], "paths": paths,
    }


def api_catalog(base):
    return {"linkset": [{
        "anchor": f"{base}{API}/",
        "service-desc": [{"href": f"{base}{API}/openapi.json", "type": "application/json"}],
        "service-doc": [{"href": f"{base}/data/", "type": "text/html"}, {"href": f"{base}/llms.txt", "type": "text/plain"}],
    }]}


def main():
    site = json.loads((DATA / "site.json").read_text())
    bench_files = sorted((DATA / "benchmarks").glob("*.json"))
    benches = [analyze(json.loads(p.read_text())) for p in bench_files]
    bench = next((b for b in benches if b["id"] == "secfix-v2"), benches[0])
    generated = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    base = site["url"].rstrip("/")

    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "api" / "v1" / "benchmarks").mkdir(parents=True)
    (OUT / "archive").mkdir(exist_ok=True)
    for frozen in sorted((DATA / "archive").glob("*.json")):
        shutil.copyfile(frozen, OUT / "archive" / frozen.name)

    bench_payloads = {b["id"]: api_payloads(b, site, generated) for b in benches}
    payloads = bench_payloads[bench["id"]]
    pairs_by_bench = {b["id"]: (bbeh_pairs(b) if is_bbeh(b) else all_pairs(b)) for b in benches}
    pairs = pairs_by_bench[bench["id"]]
    cat = catalog(bench)
    bid = bench["id"]
    idx = payloads["index.json"]
    idx["benchmarks"] = []
    idx["versions"] = []
    archives = {}
    for b in benches:
        bbid = b["id"]
        bp = bench_payloads[bbid]
        bversion = b.get("version") or b["date"]
        arch_name, arch_sha = freeze(bp[f"benchmarks/{bbid}.json"], bbid, bversion)
        archives[bbid] = arch_name
        st = bench_stats(b)
        idx["versions"].append({
            "benchmark": bbid, "version": bversion, "url": f"{base}/archive/{arch_name}", "sha256": arch_sha,
            "note": "Frozen at publication and never edited. The live files above may change; cite this one.",
        })
        idx["benchmarks"].append({
            "id": bbid,
            "kind": b.get("kind", "secfix"),
            "title": b["title"],
            "date": b["date"],
            "version": bversion,
            "summary": b["summary"],
            "runs": [a["id"] for a in b["arms"]],
            "model_count": st["models"],
            "calls": st["calls"],
            "page": f"{base}/benchmarks/{bbid}/",
            "data": f"{base}{API}/benchmarks/{bbid}.json",
            "models": f"{base}{API}/benchmarks/{bbid}/models.json",
            "pareto": f"{base}{API}/benchmarks/{bbid}/pareto.json",
            "recommend": f"{base}{API}/benchmarks/{bbid}/recommend.json",
            "pairs": f"{base}{API}/benchmarks/{bbid}/pairs.json",
        })
        payloads[f"benchmarks/{bbid}.json"] = bp[f"benchmarks/{bbid}.json"]
        payloads[f"benchmarks/{bbid}/models.json"] = bp["models.json"]
        payloads[f"benchmarks/{bbid}/pareto.json"] = bp["pareto.json"]
        payloads[f"benchmarks/{bbid}/recommend.json"] = bp["recommend.json"]
        payloads[f"benchmarks/{bbid}/pairs.json"] = (
            bbeh_pairs_doc(b, generated) if is_bbeh(b) else pairs_doc(b, pairs_by_bench[bbid], generated)
        )
    payloads["pairs.json"] = pairs_doc(bench, pairs, generated)
    studies = [json.loads(p.read_text()) for p in sorted((DATA / "studies").glob("*.json"))]
    idx["studies"] = []
    study_archives = {}
    for s in studies:
        payloads[f"studies/{s['id']}.json"] = s
        arch_name, arch_sha = freeze(s, s["id"], s["version"])
        study_archives[s["id"]] = arch_name
        idx["studies"].append({
            "id": s["id"], "kind": s.get("kind", "study"), "title": s["title"], "date": s["date"], "version": s["version"],
            "summary": s["summary"], "page": f"{base}/studies/{s['id']}/", "data": f"{base}{API}/studies/{s['id']}.json",
            "archive": f"{base}/archive/{arch_name}", "sha256": arch_sha,
        })
    extra = model_docs(bench, cat, pairs, payloads["models.json"]["models"], generated, base)
    idx["endpoints"].update({
        "pairs": f"{base}{API}/pairs.json",
        "model": f"{base}{API}/models/{{id}}.json",
        "badge_json": f"{base}{API}/badges/{{id}}.json",
        "badge_svg": f"{base}/badges/{{id}}.svg",
        "benchmark_page": f"{base}/benchmarks/{{id}}/",
        "study_page": f"{base}/studies/{{id}}/",
        "study": f"{base}{API}/studies/{{id}}.json",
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
    picks_doc = picks.picks_doc(usable_rows(load_scores(), Registry()), ov["models"], bench, pairs, base, ov["version"] or generated[:10], generated)
    payloads["picks.json"] = picks_doc
    idx["endpoints"].update({"picks": f"{base}{API}/picks.json", "mcp": f"{base}/mcp"})
    fit_path = DATA / "fit.json"
    fit = json.loads(fit_path.read_text()) if fit_path.exists() else None
    if fit:
        payloads["fit.json"] = fit
        idx["endpoints"].update({"fit": f"{base}{API}/fit.json", "roles_page": f"{base}/roles/"})
    providers_path = DATA / "providers.json"
    providers_doc = json.loads(providers_path.read_text()) if providers_path.exists() else None
    subscriptions_path = DATA / "subscriptions.json"
    subs_doc = json.loads(subscriptions_path.read_text()) if subscriptions_path.exists() else None
    if providers_doc:
        payloads["providers.json"] = providers_doc
        for pid, pdoc in (providers_doc.get("providers") or {}).items():
            payloads[f"providers/{pid}.json"] = {
                "schema": providers_doc.get("schema", 1),
                "generated_at": providers_doc.get("generated_at"),
                "catalog_generated_at": providers_doc.get("catalog_generated_at"),
                "provider": pdoc,
            }
        idx["endpoints"].update({
            "providers": f"{base}{API}/providers.json",
            "provider": f"{base}{API}/providers/{{provider}}.json",
        })
    if subs_doc:
        payloads["subscriptions.json"] = subs_doc
        idx["endpoints"].update({
            "subscriptions": f"{base}{API}/subscriptions.json",
            "subscriptions_page": f"{base}/subscriptions/",
        })
    decisions_path = DATA / "decisions.json"
    dec = json.loads(decisions_path.read_text()) if decisions_path.exists() else None
    if dec:
        payloads["decisions.json"] = dec
        payloads["presets/decisions.json"] = decision_presets(dec, base)
        idx["endpoints"].update({"decisions": f"{base}{API}/decisions.json", "decisions_csv": f"{base}{API}/decisions.csv", "decision_presets": f"{base}{API}/presets/decisions.json", "decisions_page": f"{base}/decisions/"})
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
    if dec:
        (OUT / "api" / "v1" / "decisions.csv").write_text(decisions_csv(dec))
    pre = payloads["recommend.json"]["presets"]
    (OUT / "api" / "v1" / "presets").mkdir(exist_ok=True)
    (OUT / "cli").mkdir()
    shutil.copyfile(ROOT / "cli" / "llm-benches.mjs", OUT / "cli" / "llm-benches.mjs")
    (OUT / "api" / "v1" / "presets" / "omp-model-roles.yml").write_text(
        f"# {base}{API}/recommend.json, generated {generated}\n# {SCOPE}\n" + pre["omp"]["yaml"]
    )
    oc = {"$schema": "https://opencode.ai/config.json", **pre["opencode"]}
    (OUT / "api" / "v1" / "presets" / "opencode.json").write_text(json.dumps(oc, indent=2) + "\n")
    for b in benches:
        bbid = b["id"]
        bp = bench_payloads[bbid]
        bdir = OUT / "api" / "v1" / "benchmarks" / bbid
        bdir.mkdir(parents=True, exist_ok=True)
        if is_bbeh(b):
            (bdir / "models.csv").write_text(bbeh_models_csv(bp["models.json"]["models"]))
            continue
        (bdir / "presets").mkdir(parents=True, exist_ok=True)
        (bdir / "models.csv").write_text(models_csv(bp["models.json"]["models"]))
        bpre = bp["recommend.json"]["presets"]
        (bdir / "presets" / "omp-model-roles.yml").write_text(
            f"# {base}{API}/benchmarks/{bbid}/recommend.json, generated {generated}\n# {SCOPE}\n" + bpre["omp"]["yaml"]
        )
        boc = {"$schema": "https://opencode.ai/config.json", **bpre["opencode"]}
        (bdir / "presets" / "opencode.json").write_text(json.dumps(boc, indent=2) + "\n")

    font = asset("fonts/archivo.woff2")
    css, js = asset("style.css", {"$font": font}), asset("app.js")
    asset("posthog-1.457.11.js")  # posthog-js slim build (MIT), imported by app.js on the production host
    picks_js = asset("picks.mjs")
    compare_js = asset("compare.mjs", {"./picks.mjs": picks_js})
    host = base.split("://", 1)[-1]
    bench_stats_all = [bench_stats(b) for b in benches]
    og_benches = {}
    for b, st in zip(benches, bench_stats_all):
        bbid = b["id"]
        if bbid == "secfix-v2":
            lines = ["Which LLMs fix security bugs", "without false alarms"]
            sub = "No LLM judge: a local check accepts or rejects every fix"
            stats_og = [("Models", str(st["models"])), ("Graded calls", f'{st["calls"]:,}'), ("Cases", str(st["cases"])), ("Billed", fmt_usd(st["spend"]))]
        elif is_bbeh(b):
            lines = ["DeepSeek effort and search", "on BBEH Mini"]
            sub = "Official BBEH scorer; pinned-rate cost estimates"
            stats_og = [("Models", str(st["models"])), ("Tasks", str(st["tasks"])), ("Configs", str(st["configs"])), ("Est. cost", fmt_usd(st["spend"]))]
        else:
            lines = [b["title"], "results and data"]
            sub = "Deterministic local checks"
            stats_og = [("Models", str(st["models"])), ("Graded calls", f'{st["calls"]:,}'), ("Cases", str(st["cases"])), ("Cost", fmt_usd(st["spend"]))]
        og_benches[bbid] = og_card(
            f"og/bench-{bbid}.png",
            f'{bbid}, {b["date"]}', lines, sub, stats_og, host,
        )
    ctx = {
        "bench": bench, "pairs": pairs, "catalog": cat, "benches": benches, "studies": studies, "base": base, "host": host, "sitemap": [], "data_version": max(x for x in (ov["version"], *(bench_day(b) for b in benches), (dec or {}).get("version"), (subs_doc or {}).get("generated_at", "")[:10]) if x),
        "site": site, "indexable": indexable_pairs(bench),
        "page_tpl": Template((SRC / "page.html").read_text()),
        "common": {
            "title": esc(site["title"]), "url": esc(base), "css": css, "js": js, "font": font, "year": datetime.now(timezone.utc).year,
            "author": esc(site["author"]), "author_url": esc(site["author_url"]), "generated": esc(generated), "built": f'<time datetime="{esc(generated)}">{generated[:10]}</time>',
            "source": esc(site["source"]),
        },
    }
    ctx["study_archives"] = study_archives
    ctx.update(picks=picks_doc, compare_js=compare_js)
    home_page(ctx, benches, payloads.get("presets/roles.json"), ov, subs_doc, dec)
    catalog_pages(ctx, benches, payloads, archives)
    for s in studies:
        ours = [sum(g["ours"][k] for g in s["gap"]["tasks"]) for k in (0, 1)]
        sol = [sum(g["public_sol"][k] for g in s["gap"]["tasks"]) for k in (0, 1)]
        og_study = og_card(
            f'og/study-{s["id"]}.png',
            f'Study, {s["date"]}', ["Can orchestration lift", "a cheap model?"],
            f'{s["model"]["name"]} in six strategies on hard agent tasks',
            [("Graded attempts", str(len(s["attempts"]))), ("DeepSeek, 5 tasks", f"{ours[0]}/{ours[1]}"),
             ("Sol, leaderboard", f"{sol[0]}/{sol[1]}"), ("Spent", fmt_usd(s["spend_total_usd"]))],
            host,
        )
        study_page(ctx, s, og_study, study_archives[s["id"]])
    for b in benches:
        bench_page(ctx, b, bench_payloads[b["id"]], pairs_by_bench[b["id"]], archives[b["id"]], og_benches.get(b["id"]))
    for e in cat.values():
        model_page(ctx, e)
    for key, entries in sorted(pairs.items()):
        vs_page(ctx, key, entries)
    models_index(ctx)
    overall_page(ctx, ov, ov_archive)
    if fit:
        roles_page(ctx, fit)
    if subs_doc:
        subscriptions_page(ctx, subs_doc, providers_doc or {})
        opencode_go_page(ctx, subs_doc)
    if dec:
        decisions_page(ctx, dec)
    pick_page(ctx, picks_doc)
    cost_page(ctx, picks_doc)
    compare_index(ctx)
    changes = load_changelog()
    changelog_page(ctx, changes)
    not_found_page(ctx)
    (OUT / "feed.xml").write_text(rss(ctx, changes, site))
    (OUT / "sitemap.xml").write_text(sitemap(ctx))
    (OUT / "api" / "v1" / "openapi.json").write_text(json.dumps(openapi_doc(ctx, idx["endpoints"]), indent=2) + "\n")
    (OUT / ".well-known").mkdir()
    (OUT / ".well-known" / "api-catalog").write_text(json.dumps(api_catalog(base), indent=2) + "\n")
    for icon in ("favicon.svg", "favicon.ico", "apple-touch-icon.png"):
        shutil.copyfile(SRC / "icons" / icon, OUT / icon)
    for name in ("_headers", "robots.txt", "llms.txt"):
        src = SRC / name
        if src.exists():
            text = src.read_text().replace("$url", base)
            (OUT / name).write_text(text)
    print(f"built {OUT} ({len(payloads)} api files, {len(ctx['sitemap'])} pages, og={'yes' if RSVG else 'no'}, segno={'yes' if segno else 'no'})")


if __name__ == "__main__":
    main()
