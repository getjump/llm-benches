#!/usr/bin/env python3
"""Export aggregate BBEH search/effort results to data/benchmarks/bbeh-search-effort.json.

Reads only aggregate run files from ~/Own/omp-trajectory-search:
  runs/bbeh100/run.json            100-task search comparison (1017)
  runs/effort/run.json             84-configuration screen + finalists (1017)
  runs/effort1214/run.json         the same grid for 1214
  runs/followup16k/{1017,1214}/run.json  16k output-cap rerun on the 20-task screen

No task texts, gold answers or model outputs are exported.
"""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SRC = Path.home() / "Own" / "omp-trajectory-search"
OUT = ROOT / "data" / "benchmarks" / "bbeh-search-effort.json"

ID = "bbeh-search-effort"
TITLE = "DeepSeek search and effort on BBEH Mini"
DATE = "2026-12-15"
VERSION = "2026-12-15b"

RATES = {
    "1017": {"input": 0.026, "cached_input": 0.0013, "output": 0.26, "endpoint": "OpenRouter"},
    "1214": {"input": 0.018, "cached_input": 0.0135, "output": 0.45, "endpoint": "Inferact"},
}
SEARCH_ARMS = [
    ("baseline", "Single answer, 1024 output cap"),
    ("long", "Single extended answer, 4096 output cap"),
    ("sc4", "Self-consistency vote over 4 independent answers"),
    ("flat4", "Flat search width 4, full-text consensus"),
    ("flat8", "Flat search width 8, full-text consensus"),
    ("tree2", "Tree search beam 2 with prune/expand"),
    ("tree3", "Tree search beam 3 with prune/expand"),
]
LEVELS = ["off", "low", "high", "max"]
CATEGORIES = {
    "zebra_puzzles": 20,
    "web_of_lies": 20,
    "boardgame_qa": 20,
    "spatial_reasoning": 20,
    "time_arithmetic": 20,
}


def load(path):
    return json.loads(path.read_text())


def journal_spend(path, version):
    """Sum unique API calls in a calls.jsonl journal at cached and no-cache pinned rates."""
    if not path.exists():
        return None
    rates = RATES[version]
    cached = nocache = 0.0
    calls = 0
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        call = json.loads(line)["call"]
        inp, read, out = call.get("input", 0), call.get("read", 0), call.get("output", 0)
        cached += (rates["input"] * inp + rates["cached_input"] * read + rates["output"] * out) / 1e6
        nocache += (rates["input"] * (inp + read) + rates["output"] * out) / 1e6
        calls += 1
    return {"cached_usd": cached, "nocache_usd": nocache, "calls": calls}


def with_accuracy(row, tasks=None):
    n = tasks or row["n"]
    return {
        **row,
        "n": n,
        "accuracy": round(row["correct"] / n, 4) if n else None,
        "cost_per_1k_tasks_usd": round(row["usd"] / n * 1000, 2) if n else None,
    }


def screen_rows(rows, tasks=20):
    return [with_accuracy(r, tasks) for r in rows]


def search_rows(state):
    out = []
    for name, desc in SEARCH_ARMS:
        a = state["arms"][name]
        out.append({
            "name": name,
            "label": desc,
            "n": state["target"],
            "correct": a["correct"],
            "accuracy": round(a["correct"] / state["target"], 4),
            "usd": round(a["estimated_usd"], 6),
            "cost_per_1k_tasks_usd": round(a["estimated_usd"] / state["target"] * 1000, 2),
            "usd_per_correct": a.get("usd_per_correct"),
            "requests": a.get("requests"),
            "truncated": a.get("truncated"),
            "no_answer": a.get("no_answer"),
            "p50_ms": a.get("p50_ms"),
            "p95_ms": a.get("p95_ms"),
            "wins": a.get("wins"),
            "losses": a.get("losses"),
            "pruned_all_correct": a.get("pruned_all_correct"),
            "prunable_rounds": a.get("prunable_rounds"),
            "correct_drafts_dropped": a.get("correct_drafts_dropped"),
            "rank_fallbacks": a.get("rank_fallbacks"),
        })
    for a in out:
        a["pareto"] = not any(
            b["correct"] >= a["correct"] and b["usd"] <= a["usd"] and
            (b["correct"] > a["correct"] or b["usd"] < a["usd"])
            for b in out
        )
    return out


def arm_block(version, effort, followup, search100=None, stage_journals=None):
    screen = screen_rows(effort["screen"])
    final = screen_rows(effort["final"], 100)
    holdout = screen_rows(effort["holdout"], 80)
    old = {r["name"]: r for r in screen}
    follow = []
    for r in followup["results"]:
        o = old[r["name"]]
        follow.append({
            **with_accuracy(r, 20),
            "old_correct": o["correct"],
            "old_accuracy": round(o["correct"] / 20, 4),
            "old_usd": o["usd"],
            "old_truncated": o["truncated"],
            "delta_correct": r["correct"] - o["correct"],
            "reasoning": r.get("reasoning", 0),
            "output": r.get("output", 0),
        })
    rates = RATES[version]
    journals = stage_journals or {}
    stages = {
        "effort": journals.get("effort")
        or {"cached_usd": effort["usd"], "nocache_usd": None, "calls": effort["calls"]},
    }
    if journals.get("followup"):
        stages["followup"] = journals["followup"]
    if search100 and journals.get("search"):
        stages["search"] = journals["search"]
    cached_total = round(sum(s["cached_usd"] for s in stages.values()), 6)
    nocache_values = [s["nocache_usd"] for s in stages.values() if s.get("nocache_usd") is not None]
    nocache_total = round(sum(nocache_values), 6) if len(nocache_values) == len(stages) else None
    total_calls = sum(s.get("calls") or 0 for s in stages.values())
    return {
        "id": version,
        "name": f"DeepSeek V4.1 Flash {version}",
        "label": f"DeepSeek V4.1 Flash {version}",
        "model": effort["model"],
        "vendor": "DeepSeek",
        "openrouter": f"deepseek/deepseek-v4.1-flash-{version}",
        "endpoint": rates["endpoint"],
        "rates_usd_per_m": {k: rates[k] for k in ("input", "cached_input", "output")},
        "calls": total_calls or effort["calls"],
        "spend_usd": cached_total,
        "spend_nocache_usd": nocache_total,
        "spend_stages": {
            name: {k: (round(v, 6) if isinstance(v, float) else v) for k, v in stage.items()}
            for name, stage in stages.items()
        },
        "probe_reasoning_tokens": effort.get("probe", {}),
        "screen": screen,
        "finalists": effort.get("finalists", []),
        "holdout": holdout,
        "final": final,
        "followup_cap": followup["cap"],
        "followup_tasks": followup["tasks"],
        "followup": follow,
        **({"search100": search100} if search100 else {}),
    }


def compare_arms(a, b):
    sa = {r["name"]: r for r in a["screen"]}
    sb = {r["name"]: r for r in b["screen"]}
    common = sorted(set(sa) & set(sb))
    wins = ties = losses = 0
    for name in common:
        ca, cb = sa[name]["correct"], sb[name]["correct"]
        if cb > ca:
            wins += 1
        elif ca > cb:
            losses += 1
        else:
            ties += 1
    return {
        "a": a["id"],
        "b": b["id"],
        "metric": "correct answers on the 20-task screen",
        "matched_cells": len(common),
        "b_wins": wins,
        "a_wins": losses,
        "ties": ties,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(DEFAULT_SRC))
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    src = Path(args.src)

    e1017 = load(src / "runs/effort/run.json")
    e1214 = load(src / "runs/effort1214/run.json")
    f1017 = load(src / "runs/followup16k/1017/run.json")
    f1214 = load(src / "runs/followup16k/1214/run.json")
    search = search_rows(load(src / "runs/bbeh100/run.json"))

    def stage_journals(version, with_search=False):
        out = {}
        effort_path = src / ("runs/effort1214/calls.jsonl" if version == "1214" else "runs/effort/calls.jsonl")
        for name, path in (
            ("effort", effort_path),
            ("followup", src / f"runs/followup16k/{version}/calls.jsonl"),
            ("search", src / "runs/bbeh100/calls.jsonl" if with_search else None),
        ):
            if path is None:
                continue
            journal = journal_spend(path, version)
            if journal:
                out[name] = journal
        return out

    arms = [
        arm_block("1017", e1017, f1017, search100=search, stage_journals=stage_journals("1017", True)),
        arm_block("1214", e1214, f1214, stage_journals=stage_journals("1214")),
    ]
    cmp = compare_arms(arms[0], arms[1])

    final_1017 = max(arms[0]["final"], key=lambda r: (r["correct"], -r["usd"]))
    final_1214 = max(arms[1]["final"], key=lambda r: (r["correct"], -r["usd"]))
    cheap_1017 = min(arms[0]["final"], key=lambda r: (r["usd"], -r["correct"]))
    cheap_1214 = min(arms[1]["final"], key=lambda r: (r["usd"], -r["correct"]))
    long_arm = next(r for r in search if r["name"] == "long")
    tree3 = next(r for r in search if r["name"] == "tree3")
    base = next(r for r in search if r["name"] == "baseline")

    findings = [
        f"On the 84 matched screen configurations (20 tasks each), 1214 beats 1017 in {cmp['b_wins']} cells, "
        f"loses in {cmp['a_wins']} and ties in {cmp['ties']}.",
        f"On 100 tasks, 1214's best finalist `{final_1214['name']}` solves {final_1214['correct']}/100 for "
        f"${final_1214['usd']:.3f} estimated; 1017's best `{final_1017['name']}` solves {final_1017['correct']}/100 "
        f"for ${final_1017['usd']:.3f}.",
        f"The cheapest finalist `1:1:off:off` solves {cheap_1017['correct']}/100 (1017) and "
        f"{cheap_1214['correct']}/100 (1214) for ${cheap_1017['usd']:.3f} and ${cheap_1214['usd']:.3f}.",
        f"On the 100-task search comparison with 1017, a single extended answer (`long`, 4096 cap) solves "
        f"{long_arm['correct']}/100 for ${long_arm['usd']:.3f}; flat4 43, tree3 {tree3['correct']}, flat8 36, "
        f"tree2 36, sc4 35, baseline {base['correct']}. Tree pruning dropped correct drafts "
        f"{tree3['correct_drafts_dropped']} times across {tree3['prunable_rounds']} rounds with a correct draft.",
        "With a 16384-token output cap on the 20-task screen, truncated arms recover: 1017 `1:1:max:max` "
        "5->13/20, 1214 `4:1:high:high` 10->14/20, 1017 `4:1:low:low` 11->16/20; the `off` arms stay cheapest.",
    ]

    doc = {
        "schema": 1,
        "kind": "bbeh",
        "id": ID,
        "title": TITLE,
        "date": DATE,
        "version": VERSION,
        "summary": (
            "How much accuracy does a DeepSeek V4.1 Flash answer gain from reasoning effort, wider search and "
            "tree pruning on BBEH Mini, and what does it cost? 100 tasks from five BBEH categories, the official "
            "BBEH scorer, 84 configurations per model version, 1017 vs 1214, plus a 16k output-cap follow-up."
        ),
        "provider": "OpenRouter (1017) and Inferact (1214)",
        "cost_source": "Estimated from pinned per-token rates, not provider-billed receipts.",
        "comparability": (
            "Two DeepSeek V4.1 Flash versions and one 100-task BBEH Mini subset. Configurations within a model "
            "are comparable; the 20-task screen is noisy. This is not a cross-model or cross-vendor ranking."
        ),
        "corpus": {
            "dataset": "BBEH Mini",
            "dataset_url": "https://github.com/google-deepmind/bbeh/tree/80d12ca916b7158f22293fcf3144f4d3d854d4be",
            "revision": "80d12ca916b7158f22293fcf3144f4d3d854d4be",
            "tasks": 100,
            "screen_tasks": 20,
            "holdout_tasks": 80,
            "categories": len(CATEGORIES),
            "category_counts": CATEGORIES,
            "scorer": "official BBEH evaluate_correctness run locally; gold labels are never sent to the model",
        },
        "caveats": [
            "BBEH Mini subset: 100 tasks, 20 per category, one sample per configuration; not the full BBEH leaderboard.",
            "Only two DeepSeek V4.1 Flash versions are measured: no other models or vendors.",
            "Costs are estimates from pinned per-token rates (1017: $0.026 in / $0.0013 cached / $0.26 out; 1214: $0.018 / $0.0135 / $0.45), not provider-billed receipts.",
            "Screen, holdout and finalist row costs use no-cache rates and are cumulative per configuration; shared calls across configurations are counted once in the full-campaign totals from the call journals (effort grid, 16k follow-up, and the 100-task search run for 1017).",
            "The 84-configuration grid is screened on 20 tasks; finalists are re-run on the other 80 and reported on all 100.",
            "Thinking effort is a requested parameter; the probe records reasoning tokens, not whether the endpoint implements four distinct levels.",
            "Task texts, gold answers and model outputs are not published.",
        ],
        "findings": findings,
        "comparison": cmp,
        "arms": arms,
    }
    out = Path(args.out)
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=True) + "\n")
    print(f"wrote {out} ({len(arms)} arms, {len(arms[0]['screen'])} screen cells each)")


if __name__ == "__main__":
    main()
