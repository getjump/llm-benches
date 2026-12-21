#!/usr/bin/env python3
import argparse
import csv
import io
import json
import re
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCORES = ROOT / "data" / "external" / "scores.json"
MODELS = ROOT / "data" / "models.json"
EPOCH = "https://epoch.ai/data/benchmark_data.zip"
HUB = "https://hub.harborframework.com/datasets/terminal-bench/terminal-bench/latest"
VALS = "https://www.vals.ai/benchmarks/terminal-bench-4"
ARENA = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset"
ARENA_API = "https://datasets-server.huggingface.co/filter"
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}

ALIASES = {
    "Amazon Ergo 1.0": {"ergo", "ergo 1.0"},
    "DeepSeek V4 Pro": {"deepseek v4"},
    "DeepSeek V4 Pro 0813": {"deepseek v4 pro 20260813"},
    "DeepSeek V4.1 Flash": {"deepseek v4.1 flash 20260910"},
    "Mistral Large 4": {"mistral large 4 0"},
    "Muse Ember": {"muse ember 1.0"},
    "Muse Spark 1.3": {"muse spark 1.3 max"},
    "Muse Wonder": {"wonder"},
    "Nemotron 3.5 Super VL": {"nvidia nemotron 3.5 super vl 120b a12b", "nemotron 3.5 super vl 120b a12b"},
    "Nova 2 Lite": {"amazon nova 2 lite"},
    "Qwen3.8 Max": {"qwen3.8 max 0902", "qwen 3.8 max 0902"},
    "Qwen4 Max": {"qwen 4 max"},
    "Hy4": {"hy4 fp8 modal"},
    "Kimi K3.1 Pro": {"kimi k3.1 pro together"},
}
NOT_THIS_SNAPSHOT = {"Qwen3.8 Max": {"qwen3.8 max"}}
SKIP_IDS = {"mistralai_mistral-large-4-oss"}


def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "llm-benches-refresh/1"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def norm(s):
    s = re.sub(r"[^a-z0-9.]+", " ", s.lower()).strip()
    return re.sub(r"(?<=[a-z]) (\d) (\d)\b", r" \1.\2", s)


def matcher(names):
    table = {}
    for name in names:
        keys = {norm(name), *(norm(a) for a in ALIASES.get(name, ()))} - {norm(x) for x in NOT_THIS_SNAPSHOT.get(name, ())}
        if name.startswith("Claude "):
            keys.add(norm(name[len("Claude "):]))
        for k in keys:
            if k in table and table[k] != name:
                raise SystemExit(f"label {k!r} maps to both {table[k]} and {name}")
            table[k] = name
    return lambda label: table.get(norm(label))


def row(model, bench, version, variant, score, unit, url, kind, published, notes):
    return {"model": model, "bench": bench, "version": version, "variant": variant, "score": score, "unit": unit,
            "source_url": url, "source_kind": kind, "published": published, "notes": notes}


def epoch(match, raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        rows = list(csv.DictReader(io.TextIOWrapper(z.open("gpqa_diamond.csv"), "utf-8")))
    out, missed = [], set()
    for r in rows:
        vid = r["Model version"]
        base, _, eff = vid.rpartition("_")
        if eff not in EFFORTS:
            base, eff = vid, "default"
        name = match(base)
        if not name:
            missed.add(vid)
            continue
        if not r["mean_score"]:
            continue
        out.append(row(name, "gpqa-diamond", "Epoch", f"effort {eff}; no tools; pass@1 mean", round(float(r["mean_score"]) * 100, 2), "percent",
                       EPOCH, "independent-eval", r["Release date"] or None,
                       f"Epoch AI own run (file gpqa_diamond.csv); stderr {float(r['stderr'] or 0) * 100:.2f}; Epoch version id {vid}; hub page https://epoch.ai/benchmarks/gpqa-diamond. published = model release date column."))
    return out, missed


def harbor(match, raw):
    text = "".join(json.loads(f'"{m}"') for m in re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', raw.decode()))
    dec, out, missed, seen = json.JSONDecoder(), [], set(), set()
    for m in re.finditer(r'\{"id":"[0-9a-f-]{36}","leaderboard_id"', text):
        o, _ = dec.raw_decode(text, m.start())
        if o["id"] in seen or o.get("status") != "display":
            continue
        seen.add(o["id"])
        meta, label = o["metadata"], o["metadata"]["model_display"]["label"]
        name = match(label)
        if not name:
            missed.add(label)
            continue
        r = row(name, "terminal-bench", "4.1", f"{meta['agent_display']['label']}, reasoning={(meta.get('reasoning_effort') or 'none').lower()}",
                float(re.search(r"[\d.]+", o["metrics"]["display_accuracy"])[0]), "percent", HUB, "official-leaderboard", meta.get("date"),
                "Harbor Hub official TB 4.1 leaderboard (same data as tbench.ai); published = model release date column.")
        if o["metrics"].get("total_cost_usd") and o["metrics"].get("successes"):
            r.update(cost_usd=round(o["metrics"]["total_cost_usd"], 2), trials=o["metrics"]["n_trials"], solved=o["metrics"]["successes"])
        out.append(r)
    return out, missed


def vals(match, raw):
    html = raw.decode()
    m = re.search(r"Updated (\d+)/(\d+)/(\d{4})", html)
    published = f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
    out, missed = [], set()
    for vid, label, harness, score in re.findall(r'<th scope="row">\s*<a href="/models/([^"]+)">([^<]+)</a>\s*</th>\s*<td>([^<]*)</td>\s*<td>([\d.]+)%</td>', html):
        name = None if vid in SKIP_IDS else match(label)
        if not name:
            missed.add(label)
            continue
        out.append(row(name, "terminal-bench", "4.0 Vals", f"{harness} (Vals harness); reasoning setting not stated in table; Vals label '{label}'",
                       float(score), "percent", VALS, "independent-eval", published,
                       f"Vals Terminal-Bench 4.0 (page updated {published}); Vals 4.0 = tbench 4.0 task set, one harness for every model; the table is not identical to the official Harbor 4.0/4.1 runs."))
    return out, missed


def arena(match):
    rows, total = [], None
    while total is None or len(rows) < total:
        q = urllib.parse.urlencode({"dataset": "lmarena-ai/leaderboard-dataset", "config": "text_style_control", "split": "latest",
                                    "where": "\"category\"='overall'", "offset": len(rows), "length": 100})
        doc = json.loads(get(f"{ARENA_API}?{q}"))
        total = doc["num_rows_total"]
        if not doc["rows"]:
            break
        rows += [r["row"] for r in doc["rows"]]
    if len(rows) != total:
        raise SystemExit(f"arena: got {len(rows)} of {total} rows")
    dates = {r["leaderboard_publish_date"][:10] for r in rows}
    if len(dates) != 1:
        raise SystemExit(f"arena: mixed snapshot dates {dates}")
    date, out, missed = dates.pop(), [], set()
    for r in rows:
        label = r["model_name"]
        dated = re.search(r"\((?:[^()]*, )?(\d{8})\)", label)
        base = re.sub(r"\s*\([^()]*\)\s*$", "", label)
        name = match(f"{base} {dated[1]}") if dated else match(base)
        if not name:
            missed.add(label)
            continue
        out.append(row(name, "lmarena-text", date, "style control (arena default view)", round(r["rating"], 1), "elo", ARENA, "official-leaderboard", date,
                       f"Arena label \"{label}\"; 95% CI {r['rating_lower']:.1f}-{r['rating_upper']:.1f}; votes {int(r['vote_count'])}; rank {int(r['rank'])}; HF dataset lmarena-ai/leaderboard-dataset split latest, config text_style_control, category overall."))
    return out, missed, date


def main():
    ap = argparse.ArgumentParser(description="Refresh data/external/scores.json from the public leaderboards; archived tables are kept as they are")
    ap.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--revision", type=int, default=1, help="2 or more when a table of the same date is already published")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--show-missed", action="store_true")
    args = ap.parse_args()
    doc = json.loads(SCORES.read_text())
    names = {r["model"] for r in doc["rows"] if r.get("model")} | set(json.loads(MODELS.read_text())["models"])
    match = matcher(sorted(names))
    g, m1 = epoch(match, get(EPOCH))
    h, m2 = harbor(match, get(HUB))
    v, m3 = vals(match, get(VALS))
    a, m4, arena_date = arena(match)
    live = {("gpqa-diamond", "Epoch"): g, ("terminal-bench", "4.1"): h, ("terminal-bench", "4.0 Vals"): v, ("lmarena-text", arena_date): a}
    old = {}
    for r in doc["rows"]:
        old.setdefault((r["bench"], r["version"]), []).append(r)
    old_arena = [k for k in old if k[0] == "lmarena-text"]
    for key, rows in live.items():
        was = old.get(key) or (old[old_arena[0]] if key[0] == "lmarena-text" and old_arena else [])
        best = lambda rs: {n: max(x["score"] for x in rs if x["model"] == n) for n in {x["model"] for x in rs}}
        b0, b1 = best(was), best(rows)
        print(f"{key[0]} {key[1]}: {len(rows)} rows, {len(b1)} models (was {len(b0)})")
        print("  new:", ", ".join(f"{n} {b1[n]}" for n in sorted(b1.keys() - b0.keys())) or "-")
        print("  gone:", ", ".join(sorted(b0.keys() - b1.keys())) or "-")
        print("  changed:", ", ".join(f"{n} {b0[n]}->{b1[n]}" for n in sorted(b0.keys() & b1.keys()) if abs(b0[n] - b1[n]) > 0.05) or "-")
        if not rows or len(b1) < 0.8 * len(b0):
            raise SystemExit(f"{key}: too few models, the page format may have changed; nothing written")
    fams = {}
    for m in (m1, m2 | m3, m4):
        for k in {norm(re.sub(r"_[a-z]+$|\s*\([^()]*\)\s*$", "", x)) for x in m}:
            fams[k] = fams.get(k, 0) + 1
    listed = {norm(m["name"]): m["name"] for m in json.loads(sorted(SCORES.parent.glob("openrouter-*.json"))[-1].read_text())["models"].values() if m["name"]}
    print("on OpenRouter, scored in 2+ families, not in data/models.json:", ", ".join(sorted(listed[k] for k, n in fams.items() if n > 1 and k in listed)) or "-")
    fresh = {norm(x) for x in m2 | m3} & set(listed)
    print("on OpenRouter, in a Terminal-Bench table, not in data/models.json:", ", ".join(sorted(listed[k] for k in fresh)) or "-")
    if args.show_missed:
        for n, m in (("epoch", m1), ("harbor", m2), ("vals", m3), ("arena", m4)):
            print(f"{n} not tracked:", ", ".join(sorted(m)))
    drop = set(live) | set(old_arena)
    rows = [r for r in doc["rows"] if (r["bench"], r["version"]) not in drop] + [r for rs in live.values() for r in rs]
    rows.sort(key=lambda r: (r["bench"], r["version"], r["model"].lower(), -r["score"], r["variant"] or ""))
    for fam in doc["families"]:
        if fam["id"] == "lmarena-text":
            fam["versions"] = [arena_date]
    doc.update(version=args.date + (f".{args.revision}" if args.revision > 1 else ""), collected=args.date, rows=rows,
               note=f"Live tables (Terminal-Bench 4.1, Vals Terminal-Bench 4.0, Epoch GPQA Diamond, LMArena Text) collected on {args.date} by scripts/refresh_scores.py; archived tables (Terminal-Bench 4.0, Vals 2.1 and 2.0, Vals SWE-bench Verified) collected on 2026-12-04. Third-party numbers stay under their publishers' terms; every row links its source.")
    if not args.dry_run:
        SCORES.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
        print(f"wrote {SCORES} ({len(rows)} rows)")


if __name__ == "__main__":
    main()
