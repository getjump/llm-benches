#!/usr/bin/env python3
import argparse
import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ARMS = {
    "main": {
        "label": "Oracle, 2 seeds",
        "short": "Oracle",
        "oracle": True,
        "recon_classes": 20,
        "instrument_classes": 7,
        "blurb": "The main run: 9 models, 20 bug classes x 2 seeds, plus 7 detector-writing tasks. The model works with the case's local check.",
        "status": "8 of 9 models completed all 94 tasks. The run stopped on a transient disk error while Hy4 was at 5/94.",
    },
    "premium": {
        "label": "Premium models",
        "short": "Premium",
        "oracle": True,
        "recon_classes": 10,
        "instrument_classes": 7,
        "blurb": "10 expensive models, 10 bug classes x 1 seed, plus 7 detector-writing tasks. All rows completed 27/27; no budget cap fired.",
        "status": "Completed.",
    },
    "supplemental": {
        "label": "New models",
        "short": "New",
        "oracle": True,
        "recon_classes": 20,
        "instrument_classes": 7,
        "blurb": "6 newly listed models, 20 bug classes x 1 seed, plus 7 detector-writing tasks, $2 cap per model.",
        "status": "Completed; two models hit the $2 cap.",
    },
    "blind": {
        "label": "Blind, no oracle",
        "short": "Blind",
        "oracle": False,
        "recon_classes": 10,
        "instrument_classes": 0,
        "blurb": "The 8 main models, 10 bug classes x 1 seed, without the local check: the model must decide on its own whether the file is vulnerable.",
        "status": "Completed.",
    },
}

NOTES = {
    ("main", "Hy4"): "Partial, 5/94 tasks. Only an OpenRouter route was available, calls took 26-416 s, and the run stopped on an unrelated disk error. Not a model-quality result.",
    ("supplemental", "Amazon Ergo 1.0"): "Hit the $2 cap at 32/47 tasks, before any detector-writing task.",
    ("supplemental", "Qwen4 Max"): "Hit the $2 cap after 3 calls; all 3 answers were invalid JSON.",
    ("supplemental", "Nova 2 Lite"): "Never claimed a bug: missed all 20 positive cases.",
}

FINDINGS = [
    "GPT-6.2 Sol leads the main run: 26 of 40 bugs fixed with the check accepting the fix, F1 0.667, $1.33 for 94 tasks. Kimi K3.1 Pro is second (16/40) and writes the most detector rules that generalize (4 of 7).",
    "Cheap is not the same as good. Muse Ember ($0.09) and GLM 5.3 Flash ($0.12) fix 14 and 12 bugs, but raise 10 and 12 false alarms on 40 already-fixed controls.",
    "A premium price does not buy recall. Gemini 4 Neon and Grok 4.7 lead the premium run at 6/10; Gemini 4 Carbon and Claude Opus 5.5 cost more and fix fewer. GPT-6.1 Terra also fixes 6/10 at a sixth of Neon's cost, with 3 false alarms.",
    "Without the local check, the best model fixes 3 of 10 and every model raises false alarms. Blind triage alone is not safe.",
    "Writing a detector rule that holds up on held-out files is the weak half: the best models reach 4 of 7, most reach 1 to 3.",
]

BASELINE_LABELS = {
    "baseline:always": "Always says vulnerable",
    "baseline:keyword": "Keyword matcher",
    "baseline:never": "Never says vulnerable",
}


def slug(name):
    return re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-")


def r(x, n=4):
    return None if x is None else round(float(x), n)


def outcome_counts(db, arm, model):
    rows = db.execute(
        "select task_type, coalesce(kind,''), outcome, count(*) from calls "
        "where arm=? and model=? group by 1,2,3",
        (arm, model),
    ).fetchall()
    c = {}
    for task_type, kind, outcome, n in rows:
        c[(task_type, kind, outcome)] = n
    pos = sum(n for (t, k, _), n in c.items() if t == "recon" and k == "positive")
    neg = sum(n for (t, k, _), n in c.items() if t == "recon" and k == "negative")
    return {
        "positives": pos,
        "negatives": neg,
        "no_answer": sum(n for (t, _, o), n in c.items() if t == "recon" and o == "no_answer"),
        "true_negative": c.get(("recon", "negative", "true_negative"), 0),
        "instrument_scored": c.get(("instrument", "", "scored"), 0),
        "instrument_invalid_rule": c.get(("instrument", "", "invalid_rule"), 0),
        "instrument_no_answer": c.get(("instrument", "", "no_answer"), 0),
    }


def seed_stability(db, arm, model):
    row = db.execute(
        "with r as (select class, kind, seed, outcome, coalesce(confirmed, 0) as ok from calls "
        "where arm=? and model=? and task_type='recon') "
        "select count(*), sum(a.outcome = b.outcome), "
        "sum(a.kind = 'positive' and a.ok <> b.ok), sum(a.kind = 'positive'), "
        "sum(a.kind = 'negative' and (a.outcome = 'false_positive') <> (b.outcome = 'false_positive')), "
        "sum(a.kind = 'negative') "
        "from r a join r b on a.class = b.class and a.kind = b.kind and a.seed = 0 and b.seed = 1",
        (arm, model),
    ).fetchone()
    pairs = row[0] or 0
    if not pairs:
        return None
    return {
        "pairs": pairs,
        "same_outcome": row[1],
        "positive_pairs": row[3],
        "fix_flips": row[2],
        "negative_pairs": row[5],
        "alarm_flips": row[4],
    }


def export(db_path, out_path):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    catalog = json.loads((ROOT / "data" / "models.json").read_text())["models"]

    experiments = {row["arm"]: row for row in db.execute("select * from experiments")}
    arms = []
    for arm_id, meta in ARMS.items():
        exp = experiments[arm_id]
        models = []
        for s in db.execute(
            "select * from model_summary where arm=? order by f1 desc, total_cost asc", (arm_id,)
        ):
            name = s["model"]
            info = catalog.get(name, {})
            counts = outcome_counts(db, arm_id, name)
            complete = s["tasks"] == s["planned_tasks"]
            cap = s["budget_cap"]
            flags = []
            if not complete:
                flags.append("partial")
            if cap and s["total_cost"] >= cap and not complete:
                flags.append("cap_hit")
            if (arm_id, name) == ("main", "Hy4"):
                flags.append("infra_failure")
            has_instrument = meta["instrument_classes"] > 0 and s["instrument_classes"]
            models.append({
                "id": slug(name),
                "name": name,
                "vendor": info.get("vendor"),
                "openrouter": info.get("openrouter"),
                "tasks": s["tasks"],
                "planned_tasks": s["planned_tasks"],
                "complete": complete,
                "flags": flags,
                "note": NOTES.get((arm_id, name)),
                "recon": {
                    "positives": counts["positives"],
                    "negatives": counts["negatives"],
                    "confirmed": s["confirmed"],
                    "unconfirmed": s["unconfirmed"],
                    "missed": s["missed"],
                    "false_positive": s["false_positive"],
                    "true_negative": counts["true_negative"],
                    "wrong_class": s["wrong_class"],
                    "no_answer": counts["no_answer"],
                    "claimed": s["claimed"],
                    "precision": r(s["precision"]),
                    "recall": r(s["recall"]),
                    "f1": r(s["f1"]),
                    "recall_ci95": [r(s["ci_low"]), r(s["ci_high"])],
                },
                "instrument": {
                    "classes": s["instrument_classes"],
                    "generalized": s["generalized"],
                    "clean_rules": s["clean_rules"],
                    "heldout_recall": r(s["heldout_recall"]),
                    "heldout_specificity": r(s["heldout_specificity"]),
                } if has_instrument else None,
                "cost": {
                    "total_usd": r(s["total_cost"]),
                    "per_task_usd": r(s["cost_per_task"], 6),
                    "per_confirmed_usd": r(s["cost_per_confirmed"]),
                    "cap_usd": cap,
                    "total_tokens": s["total_tokens"],
                    "cache_hit_share": r(s["cache_hit_share"]),
                },
                "stability": seed_stability(db, arm_id, name) if complete and exp["seeds"] > 1 else None,
                "latency_s": {"p50": r(s["p50_wall"], 1), "p95": r(s["p95_wall"], 1)},
                "reliability": {
                    "invalid_output_rate": r(s["invalid_json_rate"]),
                    "timeout_rate": r(s["timeout_rate"]),
                    "refusal_rate": r(s["refusal_rate"]),
                },
            })
        baselines = [
            {
                "id": b["model"].split(":", 1)[1],
                "name": BASELINE_LABELS.get(b["model"], b["model"]),
                "recon_claims": b["recon_claims"],
                "recon_confirmed": b["recon_confirmed"],
                "recon_false_positive": b["recon_false_positive"],
                "instrument_rules": b["instrument_rules"],
                "instrument_avg_score": r(b["avg_score"]),
                "instrument_generalized": b["generalized"],
                "negative_hits": b["neg_hits"],
            }
            for b in db.execute("select * from baselines where arm=? order by model", (arm_id,))
        ]
        model_calls = db.execute(
            "select count(*) from calls where arm=? and model not like 'baseline:%'", (arm_id,)
        ).fetchone()[0]
        arms.append({
            "id": arm_id,
            **meta,
            "seeds": exp["seeds"],
            "thinking": exp["thinking"],
            "cap_usd": exp["cap_usd"],
            "started_at": exp["started_at"],
            "finished_at": exp["finished_at"] or None,
            "spend_usd": r(exp["spend"], 3),
            "model_calls": model_calls,
            "models": models,
            "baselines": baselines,
        })

    harness = {row["omp_version"] for row in experiments.values()}
    bench = {
        "id": "secfix-v2",
        "title": "Security fix benchmark v2",
        "date": "2026-12-04",
        "summary": "Given a file and a local check for one bug class, does the model find the bug, produce a minimal fix the check accepts, and stay quiet on already-fixed controls? A second task asks it to write a detector rule that must generalize to held-out files.",
        "corpus": {"cases": 197, "classes": 175, "multi_file_classes": 7},
        "harness": sorted(harness),
        "provider": "OpenRouter",
        "cost_source": "provider-billed",
        "comparability": "Runs used different harness revisions. Compare models within one run, not across runs.",
        "findings": FINDINGS,
        "spend_usd": r(sum(a["spend_usd"] for a in arms), 3),
        "aborted_spend_usd": 4.64,
        "arms": arms,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(bench, indent=2, ensure_ascii=True) + "\n")
    print(f"wrote {out_path} ({len(arms)} arms, {sum(len(a['models']) for a in arms)} rows)")


def main():
    ap = argparse.ArgumentParser(description="Export aggregate-only results from a model-eval v2 SQLite store")
    ap.add_argument("sqlite", type=Path)
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "benchmarks" / "secfix-v2.json")
    args = ap.parse_args()
    export(args.sqlite, args.out)


if __name__ == "__main__":
    main()
