#!/usr/bin/env python3
import argparse
import hashlib
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP = ROOT / "data" / "external" / "decision-map.json"
OUT = ROOT / "data" / "decisions.json"
JB_REPO = "fstandhartinger/model-market-comparison"
JB_LIST = f"https://api.github.com/repos/{JB_REPO}/contents/data"
DI = "https://huggingface.co/spaces/multimodalart/jev-decision-index/resolve/main/data/"
CATALOGS = {
    "vercel": "https://ai-gateway.vercel.sh/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models?output_modalities=decisions",
    "opencode-go": "https://opencode.ai/inference/go/v1/models",
}
TOKENS = 1000
TIE = 0.9
NEAR_BEST = 10
TASK_NEAR = 3
TASK_BUDGET = 0.02
MAX_GAP = 10
RANK_SHIFT = 3
OPEN_TOP = 15
BUDGETS = [0.01, 0.02, 0.05, 0.1]
SCALES = ["decision_index", "jevbench_e2", "jevbench_e1"]
TASKS = [
    ("intent", "Route a message to an intent or queue", [4, 5]),
    ("tools", "Choose a tool or the next action for an agent", [1, 3, 62]),
    ("ranking", "Rank search results, documents and products", [2, 36, 37]),
    ("grounding", "Check an answer or a claim against its source", [59, 61]),
    ("sentiment", "Sentiment and stance in reviews, news and comments", [38, 39, 41]),
    ("contracts", "Clauses in contracts and clues in long texts", [11, 32]),
    ("phishing", "Phishing emails", [56]),
    ("reasoning", "Questions that need knowledge and reasoning", [25, 57, 58]),
]
USE_CASES = [
    ("model_routing", "Model routing"),
    ("search_retrieval", "Search and retrieval"),
    ("customer_support", "Customer support"),
    ("llm_guardrails", "LLM guardrails"),
    ("moderation_trust_safety", "Moderation"),
    ("financial_crime", "Financial crime"),
    ("legal_compliance", "Legal and compliance"),
    ("recruiting", "Recruiting"),
]


def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "llm-benches-refresh/1"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def rnd(x, n=1):
    return None if x is None else round(x, n)


def per_million(x):
    return None if x is None else round(float(x) * 1e6, 6)


def offers(raw):
    out = {}
    for m in raw["vercel"]["data"]:
        if m.get("type") != "evaluation":
            continue
        p = m.get("pricing") or {}
        req = p.get("request")
        out[("vercel", m["id"])] = {
            "usd_per_m": per_million(p.get("input")), "usd_per_request": float(req) if req else None,
            "context": m.get("context_window") or None, "inputs": None, "name": m.get("name"), "open": None,
        }
    for m in raw["openrouter"]["data"]:
        if m["id"].startswith("~"):
            continue
        p = m.get("pricing") or {}
        req = float(p.get("request") or 0)
        out[("openrouter", m["id"])] = {
            "usd_per_m": per_million(p.get("prompt")), "usd_per_request": req or None,
            "usd_per_m_output": per_million(p.get("completion")) or None,
            "context": m.get("context_length") or None, "inputs": m["architecture"]["input_modalities"],
            "name": m["name"].split(": ", 1)[-1], "open": bool(m.get("hugging_face_id")),
        }
    for m in raw["opencode-go"]["data"]:
        if m.get("type") != "decision":
            continue
        price = (((m.get("pricing") or m.get("cost") or {}).get("text") or {}).get("input") or {}).get("price")
        out[("opencode-go", m["id"])] = {
            "usd_per_m": price, "usd_per_request": None, "context": None, "inputs": None, "name": m.get("name") or m["id"], "open": None,
        }
    return out


def frontier(rows, key):
    front, best = [], None
    for m in sorted((m for m in rows if m["scores"][key] is not None and m["price"]["usd_per_1k"]), key=lambda m: (m["price"]["usd_per_1k"], -m["scores"][key])):
        if best is None or m["scores"][key] > best:
            front.append(m["id"])
            best = m["scores"][key]
    return front


def best_of(rows, key):
    rows = [m for m in rows if m["scores"][key] is not None]
    return max(rows, key=lambda m: (m["scores"][key], -m["price"]["usd_per_1k"])) if rows else None


def ranks(rows, key):
    order = sorted(rows, key=lambda m: -m["scores"][key])
    return {m["id"]: i + 1 for i, m in enumerate(order)}


def build(raw, mapping, jb, jb_name, di_v, di_i, today):
    found = offers(raw)
    known = {(c, i) for m in mapping["models"] for c, ids in m["catalogs"].items() for i in ids}
    unmapped = sorted(f"{c}:{i}" for c, i in found if (c, i) not in known and i not in mapping["ignore"])
    pools = {"e1": jb["artifact"]["systems"], "e2": jb["epochs"]["e2"]["artifact"]["systems"]}
    jb_rows = {(p, s["key"]): s for p, ss in pools.items() for s in ss}
    di_scores = {m["engine"]: m for m in di_v["models"]}
    di_detail = {m["engine"]: m for m in di_i["models"]}
    di_detail["jev"] = di_i["jev"]

    models, missing = [], []
    for m in mapping["models"]:
        offered = [{"catalog": c, "id": i, **found[(c, i)]} for c, ids in m["catalogs"].items() for i in ids if (c, i) in found]
        if not offered:
            missing.append(m["id"])
            continue
        promo = m.get("promo")
        promo = promo if promo and promo["until"] >= today else None
        per_1k = []
        for o in offered:
            o["usd_per_1k"] = round(o["usd_per_request"] * 1000, 6) if o["usd_per_request"] else o["usd_per_m"] and round(o["usd_per_m"] * TOKENS / 1000, 6)
            if o["usd_per_1k"]:
                per_1k.append(o["usd_per_1k"])
        now = min(per_1k) if per_1k else None
        if promo and now and now >= promo["standard_usd_per_m"] * TOKENS / 1000:
            promo = None
        price = {
            "usd_per_1k": max(now, promo["standard_usd_per_m"] * TOKENS / 1000) if promo and now else now,
            "current_usd_per_1k": now,
            "promo_until": promo["until"] if promo else None,
            "promo_source": promo["source"] if promo else None,
            "free_offer": any(not o["usd_per_1k"] for o in offered),
            "per_request": any(o["usd_per_request"] for o in offered),
            "output_billed": any(o.get("usd_per_m_output") for o in offered),
        }
        link = m.get("jevbench")
        s = jb_rows.get((link["pool"], link["key"])) if link else None
        if link and not s:
            sys.exit(f"JevBench row {link['pool']}/{link['key']} for {m['id']} not found")
        jev = None
        if s:
            hosted = s["endpoint_kind"] == "api"
            cases = ((s.get("v16") or {}).get("breakdowns") or {}).get("usecase") or {}
            jev = {
                "pool": link["pool"], "key": link["key"], "name": s["display"],
                "intelligence": rnd(s["axes"]["intelligence"]), "calibration": rnd(s["axes"]["calibration"]),
                "p50_s": rnd(s["speed"].get("p50_s_raw"), 3) if hosted else None,
                "p95_s": rnd(s["speed"].get("p95_s_raw"), 3) if hosted else None,
                "hosted": hosted, "measured_on": s.get("last_measured_on"), "ranked": bool(s.get("ranked")),
                "use_cases": {k: {"score": rnd(cases[k]["score"], 0), "n": cases[k]["n"]} for k, _ in USE_CASES if k in cases and cases[k]["score"] is not None} if link["pool"] == "e2" else {},
            }
        di = None
        if m.get("decision_index"):
            v = di_scores.get(m["decision_index"])
            if not v:
                sys.exit(f"Decision Index row {m['decision_index']} for {m['id']} not found")
            res = di_detail[m["decision_index"]]["results"]
            tasks = {}
            for tid, _, ids in TASKS:
                vals = [(res.get(str(i)) or {}).get("score") for i in ids]
                tasks[tid] = None if None in vals else rnd(100 * sum(vals) / len(vals))
            di = {
                "engine": m["decision_index"], "score": v["v"], "public": v["pub"], "rank": v["rank_v"],
                "public_gap": rnd(v["pub"] - v["v"]), "tasks": tasks,
            }
        models.append({
            "id": m["id"], "name": m["name"], "vendor": m["vendor"], "offers": offered, "price": price,
            "context": min((o["context"] for o in offered if o["context"]), default=None),
            "inputs": next((o["inputs"] for o in offered if o["inputs"]), None),
            "open_weights": any(o["open"] for o in offered) or bool(s and s["endpoint_kind"] != "api"),
            "jevbench": jev, "decision_index": di, "note": m.get("note"),
            "scores": {
                "decision_index": di["score"] if di else None,
                "jevbench_e1": jev["intelligence"] if jev and jev["pool"] == "e1" else None,
                "jevbench_e2": jev["intelligence"] if jev and jev["pool"] == "e2" else None,
            },
        })

    paid = [m for m in models if m["price"]["usd_per_1k"]]
    pareto = {k: frontier(paid, k) for k in SCALES}
    for m in models:
        m["disagreement"] = None
        m["pareto"] = [k for k in SCALES if m["id"] in pareto[k]]
    for pool in ("jevbench_e1", "jevbench_e2"):
        both = [m for m in models if m["scores"][pool] is not None and m["scores"]["decision_index"] is not None]
        a, b = ranks(both, "decision_index"), ranks(both, pool)
        for m in both:
            if abs(a[m["id"]] - b[m["id"]]) >= RANK_SHIFT:
                m["disagreement"] = {"decision_index_rank": a[m["id"]], "jevbench_rank": b[m["id"]], "of": len(both), "pool": pool[-2:]}

    budgets = []
    for limit in BUDGETS:
        pool = [m for m in paid if m["price"]["usd_per_1k"] <= limit + 1e-9]
        budgets.append({"max_usd_per_1k": limit, "best": {k: (best_of(pool, k) or {}).get("id") for k in SCALES}})

    tasks = []
    for tid, label, ids in TASKS:
        rows = [m for m in paid if m["decision_index"] and m["decision_index"]["tasks"][tid] is not None]
        ok = sorted((m for m in rows if m["decision_index"]["public_gap"] <= MAX_GAP), key=lambda m: -m["decision_index"]["tasks"][tid])
        top = ok[0]
        low = next(m for m in ok if m["price"]["usd_per_1k"] <= TASK_BUDGET)
        close = low["decision_index"]["tasks"][tid] >= top["decision_index"]["tasks"][tid] - TASK_NEAR
        tasks.append({
            "id": tid, "label": label, "benchmarks": [di_i["benchmarks"][str(i)]["short"] for i in ids],
            "best": top["id"], "low_price": low["id"], "pick": low["id"] if close else top["id"], "models_compared": len(ok), "excluded": sorted(m["id"] for m in rows if m not in ok),
        })

    tops = {k: best_of(paid, k) for k in SCALES}
    value = [
        m for m in paid
        if sum(m["scores"][k] is not None for k in SCALES) >= 2
        and all(m["scores"][k] is None or m["scores"][k] >= tops[k]["scores"][k] - NEAR_BEST for k in SCALES)
    ]
    measured = [m for m in paid if m["jevbench"]]
    pool2 = [m for m in measured if m["jevbench"]["pool"] == "e2"]
    fast = [m for m in measured if m["jevbench"]["p50_s"]]
    general = []
    for key in mapping["general_llms"]:
        s = jb_rows[("e1", key)]
        general.append({
            "key": key, "name": s["display"], "intelligence": rnd(s["axes"]["intelligence"]), "calibration": rnd(s["axes"]["calibration"]),
            "usd_per_1k": rnd(s["cost"]["usd_per_1000"], 3), "p50_s": rnd(s["speed"].get("p50_s_raw"), 3), "measured_on": s.get("last_measured_on"),
        })
    picks = {
        "value": min(value, key=lambda m: (m["price"]["usd_per_1k"], -(m["scores"]["decision_index"] or 0)))["id"] if value else None,
        "accuracy": {k: tops[k]["id"] for k in SCALES},
        "cheapest": budgets[0]["best"],
        "calibration": {p: max((m for m in measured if m["jevbench"]["pool"] == p), key=lambda m: m["jevbench"]["calibration"])["id"] for p in ("e1", "e2")},
        "latency": min(fast, key=lambda m: m["jevbench"]["p50_s"])["id"],
        "media": max((m for m in pool2 if m["inputs"] and "audio" in m["inputs"]), key=lambda m: m["jevbench"]["intelligence"], default={"id": None})["id"],
        "general_llm": max((g for g in general if g["usd_per_1k"] <= 0.15), key=lambda g: (g["intelligence"] >= max(x["intelligence"] for x in general) - 2, -g["usd_per_1k"]))["key"],
    }

    hosted_engines = {m["decision_index"]["engine"] for m in models if m["decision_index"]}
    jb_open = {}
    for (pool, _), s in jb_rows.items():
        if s.get("repo"):
            jb_open[(str(s["repo"]).rstrip("/").lower())] = {"pool": pool, "intelligence": rnd(s["axes"]["intelligence"]), "calibration": rnd(s["axes"]["calibration"])}
    open_models = []
    for v in sorted(di_v["models"], key=lambda m: -(m["v"] or 0)):
        meta = (di_detail.get(v["engine"]) or {}).get("meta") or {}
        url = meta.get("model_url")
        if v["engine"] in hosted_engines or not url or not re.fullmatch(r"https://huggingface\.co/[\w.-]+/[\w.-]+/?", url) or v["v"] is None:
            continue
        open_models.append({
            "engine": v["engine"], "name": v["name"], "url": url, "score": v["v"], "public": v["pub"], "public_gap": rnd(v["pub"] - v["v"]),
            "params_b": rnd((meta.get("served_params") or 0) / 1e9) or None, "base_model": meta.get("base_model"),
            "jevbench": jb_open.get(url.rstrip("/").lower()),
        })
        if len(open_models) == OPEN_TOP:
            break

    art = jb["artifact"]
    return {
        "schema": 1,
        "version": today,
        "scope": "Decision models: they pick from options that you supply and return a probability for each option. Only models with a public API price are ranked by price.",
        "method": {
            "price": f"US dollars per 1,000 decisions of {TOKENS:,} input tokens each, from the lowest list price in the Vercel AI Gateway, OpenRouter and OpenCode Go catalogs. Free offers and temporary discounts are shown but not used for ranking. Token counts differ between vendors, so real bills differ too.",
            "match": "A benchmark result is linked to a catalog model only when the version is the same.",
            "scales": "The scores come from three tables that use different questions. Compare numbers inside one table only. There is no combined score.",
            "pareto": "A model is on the line of the chart (the Pareto line) when no model with the same or a lower price has a higher score in that table.",
            "value": f"The cheapest model that is within {NEAR_BEST} points of the best one in every table that lists it, with results in at least two tables.",
            "tasks": f"Mean of the named public benchmarks as reported by Decision Index. The low-price model is the best one at up to ${TASK_BUDGET} per 1,000 decisions. It is the pick when it is within {TASK_NEAR} points of the best model; otherwise the best model is the pick. Models whose public score is more than {MAX_GAP} points above their full score are left out of these picks, because they may have been trained on the public benchmarks.",
            "disagreement": f"We mark a model when the two benchmarks put it in places that differ by {RANK_SHIFT} or more, among the models that both measured.",
        },
        "license": "Prices, picks and Pareto lines: CC BY 4.0. JevBench scores: CC BY 4.0, Benchmark Heaven. Decision Index scores stay under their publisher's terms.",
        "thresholds": {"tokens": TOKENS, "near_best": NEAR_BEST, "task_near": TASK_NEAR, "task_budget": TASK_BUDGET, "max_public_gap": MAX_GAP, "rank_shift": RANK_SHIFT, "tie_band": TIE},
        "sources": [
            {"id": "jevbench", "name": "JevBench", "by": "Benchmark Heaven", "url": "https://benchmarkheaven.com/jev-models", "release": art["revision"], "file": jb_name, "sha256": raw["jb_sha"], "systems": sum(len(x) for x in pools.values()), "verdict": "attribution-required", "note": "Aggregate exports are CC BY 4.0. Scores are rounded here."},
            {"id": "decision_index", "name": di_v["label"], "by": "multimodalart", "url": "https://huggingface.co/spaces/multimodalart/jev-decision-index", "release": di_v["generated_utc"][:10], "sha256": raw["di_sha"], "systems": len(di_v["models"]), "verdict": "unclear", "note": "The test kit is MIT. No licence for the results was found."},
            {"id": "artificial_analysis", "name": "Artificial Analysis Decision Index", "by": "Artificial Analysis", "url": "https://artificialanalysis.ai/evaluations/artificial-analysis-decision-index", "verdict": "no", "note": "Linked only. Its terms do not allow automated collection and republication, so no numbers are copied."},
        ],
        "models": sorted(models, key=lambda m: (-(m["scores"]["decision_index"] or 0), -(m["scores"]["jevbench_e2"] or 0), -(m["scores"]["jevbench_e1"] or 0), m["name"])),
        "pareto": pareto,
        "picks": picks,
        "budgets": budgets,
        "tasks": tasks,
        "use_cases": [{"id": k, "label": n} for k, n in USE_CASES],
        "general_llms": general,
        "open_models": open_models,
    }, unmapped, missing


def main():
    ap = argparse.ArgumentParser(description="Collect decision-model benchmarks and catalog prices into data/decisions.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="write even when more than 20%% of the measured models disappear")
    args = ap.parse_args()
    mapping = json.loads(MAP.read_text())
    names = [f["name"] for f in json.loads(get(JB_LIST)) if re.fullmatch(r"jevbench-v[\d.]+-alldata\.json", f["name"])]
    jb_name = max(names, key=lambda n: tuple(int(x) for x in re.findall(r"\d+", n)))
    jb_raw = get(f"https://raw.githubusercontent.com/{JB_REPO}/main/data/{jb_name}")
    v_raw, i_raw = get(DI + "v03.json"), get(DI + "index.json")
    raw = {k: json.loads(get(u)) for k, u in CATALOGS.items()}
    raw["jb_sha"] = hashlib.sha256(jb_raw).hexdigest()
    raw["di_sha"] = hashlib.sha256(v_raw).hexdigest()
    today = datetime.now(timezone.utc).date().isoformat()
    doc, unmapped, missing = build(raw, mapping, json.loads(jb_raw), jb_name, json.loads(v_raw), json.loads(i_raw), today)
    n = sum(1 for m in doc["models"] if any(v is not None for v in m["scores"].values()))
    print(f"{len(doc['models'])} models, {n} measured; JevBench {jb_name}, Decision Index {doc['sources'][1]['release']}")
    if unmapped:
        print("not in decision-map.json:", ", ".join(unmapped))
    if missing:
        print("no longer in any catalog:", ", ".join(missing))
    if OUT.exists() and not args.force:
        before = sum(1 for m in json.loads(OUT.read_text())["models"] if any(v is not None for v in m["scores"].values()))
        if n < before * 0.8:
            sys.exit(f"refusing to write: measured models fell from {before} to {n}")
    if args.dry_run:
        return
    OUT.write_text(json.dumps(doc, indent=1, ensure_ascii=True) + "\n")
    print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
