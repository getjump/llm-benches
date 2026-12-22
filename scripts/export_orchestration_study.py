#!/usr/bin/env python3
"""Export the aggregate results of the cheap-model orchestration study to data/studies/.

Reads saved grader results, gateway ledgers and rule files from
~/Own/omp-trajectory-search/orchestration. Model calls: none.

Exported: per-attempt grade counts (task, strategy, tests passed, cost), per-experiment
aggregates and spend. Not exported: task texts, solutions, agent records, model answers,
warning texts, check scripts and grader test names (Terminal-Bench Science authors ask
not to publish task texts, solutions or trajectories).

The early-warning, check, doubt and draft numbers come from analysis/study_numbers.py in the
experiment folder. It reuses the scoring code of analysis/*_score.py and runs in the experiment's
own environment (.venv), because the check modules need Harbor.
"""
import argparse
import json
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SRC = Path.home() / "Own" / "omp-trajectory-search" / "orchestration"
OUT = ROOT / "data" / "studies" / "cheap-model-orchestration.json"

ID = "cheap-model-orchestration"
TITLE = "Can orchestration lift a cheap model on hard agent tasks?"
DATE = "2026-12-22"
VERSION = "2026-12-22"

STRATEGIES = [
    ("solo", "Solo", "One omp session works on the task from start to end."),
    ("team", "Team", "One session hands parts of the work to subagents."),
    ("review", "Review", "A fresh session of the same model reviews the result; the author fixes it, up to two rounds."),
    ("panel", "Panel", "Three independent drafts; a separate session lists where they disagree, and each disagreement is settled against the task text."),
    ("stages", "Stages", "Short sessions with an empty context; only files and notes carry over."),
    ("tested", "Tested", "Three drafts; a blind session that sees only the task writes executable checks; the draft with the best check output is kept and fixed."),
]
TB41 = ["heat-pump-warranty", "session-window-debug", "kv-live-surgery", "nextjs-performance", "risk-scorer-replay"]
PEAK_HOURS = {1, 2, 3, 6, 7, 8, 9}

SOURCES = {
    "early": "analysis/jev_score.py and analysis/jev_features_score.py, through analysis/study_numbers.py",
    "warnings": "analysis/early_score.py, through analysis/study_numbers.py",
    "doubts": "analysis/doubts_score.py, through analysis/study_numbers.py",
    "checks": ("analysis/family_score.py, through analysis/study_numbers.py (heat-pump-warranty left out: "
               "its checks read a service that is empty when a saved result is replayed)"),
    "tested_risk": "check output of the tested attempt and the replayed drafts (jobs/pilot-6-risk, jobs/pilot-6-risk-drafts)",
}
LEADERBOARD = "https://www.tbench.ai/leaderboard"


def numbers(src):
    python = src / ".venv" / "bin" / "python"
    if not python.exists():
        raise SystemExit(f"missing {python}: the experiment's environment computes the numbers")
    run = subprocess.run([str(python), "-I", "analysis/study_numbers.py"], cwd=src, capture_output=True, text=True)
    if run.returncode:
        raise SystemExit(f"analysis/study_numbers.py failed:\n{run.stderr}")
    return json.loads(run.stdout)


def behavior_note(src):
    res = json.loads((src / "public" / "early-behavior-note.json").read_text())["results"]["share_solved_higher"]["30k"]
    lo, hi = min(res.values()), max(res.values())
    return (f"Simple counts in the first 30,000 characters of the record (commands, doubt sentences, error outputs) "
            f"order between {lo:.0%} and {hi:.0%} of the same 20 pairs.")


def wilson(k, n, z=1.96):
    if not n:
        return [None, None]
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return [round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)]


def grade(trial):
    found = list(trial.glob("verifier/**/*ctrf*.json"))
    if not found:
        return None
    tests = json.loads(found[0].read_text())["results"]["tests"]
    return sum(t["status"] == "passed" for t in tests), len(tests)


def trial_cost(trial):
    res = trial / "result.json"
    if not res.exists():
        return None
    return (json.loads(res.read_text()).get("agent_result") or {}).get("cost_usd")


def collect_attempts(src):
    sys.path.insert(0, str(src / "analysis"))
    from doubts import attempts

    rows = []
    for a in attempts():
        passed, total = grade(a["trial"])
        rows.append({"task": a["task"], "strategy": a["name"].split("__")[1], "series": a["trial"].parent.name,
                     "solved": a["solved"], "tests_passed": passed, "tests_total": total,
                     "cost_usd": round(trial_cost(a["trial"]) or 0, 4)})
    for job in sorted(src.glob("jobs/pilot-6-*")):
        if not job.is_dir() or job.name.endswith("-drafts"):
            continue
        for trial in sorted(job.glob("*__*")):
            g = grade(trial)
            if not g:
                continue
            rows.append({"task": trial.name.split("__")[0], "strategy": "tested", "series": job.name,
                         "solved": g[0] == g[1], "tests_passed": g[0], "tests_total": g[1],
                         "cost_usd": round(trial_cost(trial) or 0, 4)})
    return rows


def random_band(rows, draws=20000, seed=20261222):
    old = [r for r in rows if r["strategy"] != "tested"]
    by_task = {}
    for i, r in enumerate(old):
        by_task.setdefault(r["task"], []).append(i)
    pairs = [(i, j) for ids in by_task.values() for k, i in enumerate(ids) for j in ids[k + 1:]
             if old[i]["solved"] != old[j]["solved"]]
    rng = random.Random(seed)
    values = []
    for _ in range(draws):
        score = [rng.random() for _ in old]
        good = sum((score[i] > score[j]) == bool(old[i]["solved"]) for i, j in pairs)
        values.append(good / len(pairs))
    values.sort()
    return {"pairs": len(pairs), "lo": values[int(0.025 * draws)], "hi": values[int(0.975 * draws) - 1], "draws": draws}


def repair_rows(src, rows):
    sys.path.insert(0, str(src / "analysis"))
    from repair_score import runs

    found = runs()
    cases = sorted({case for _, case in found})
    out = []
    for case in cases:
        task, strategy = case.split("__")[0], case.split("__")[1]
        series = case.split("__")[-1]
        orig = next(r for r in rows if r["task"] == task and r["strategy"] == strategy and r["series"] == series)
        item = {"task": task, "strategy": strategy, "before": round(orig["tests_passed"] / orig["tests_total"], 4)}
        for arm in ("check", "review"):
            r = found[(arm, case)]
            item[arm] = {"after": round(r["share"], 4), "solved": r["share"] == 1.0,
                         "checks_green": sum(v == "PASS" for v in r["after"]), "checks": len(r["before"])}
        out.append(item)
    order = {t: i for i, t in enumerate(["stages", "review", "solo", "team"])}
    out.sort(key=lambda x: (x["before"], x["task"], order.get(x["strategy"], 9)))
    return out


def ledger_usd(path):
    total = 0.0
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        usd = row.get("usd") or 0.0
        when = time.gmtime(row.get("at", 0))
        if "glm" in (row.get("model") or "") and when.tm_wday < 5 and when.tm_hour in PEAK_HOURS:
            usd /= 2
        total += usd
    return total


def spend(src, jev_tokens):
    groups = [
        ("Five strategies, 40 attempts", ("pilot-1-", "pilot-1b-", "pilot-2-", "pilot-2b-", "pilot-3-", "pilot-4-", "pilot-5-")),
        ("Tested strategy, 4 attempts", ("pilot-6-",)),
        ("Advisor probes", ("smoke-advisors",)),
        ("Setup and smoke runs", ("smoke-", "pilot-a-", "ledger.jsonl")),
        ("Checks written by DeepSeek", ("warncheck-",)),
        ("Checks written by glm", ("famcheck-",)),
        ("Repair test", ("repair-",)),
    ]
    sums = {label: 0.0 for label, _ in groups}
    for path in sorted(src.glob("jobs/*ledger*.jsonl")):
        name = path.name
        for label, prefixes in groups:
            if any(name.startswith(p) or name == p for p in prefixes):
                sums[label] += ledger_usd(path)
                break
        else:
            raise SystemExit(f"unassigned ledger {name}")
    out = [{"label": k, "usd": round(v, 4), "basis": "gateway ledger, Go list price (DeepSeek peak hours count double)"} for k, v in sums.items()]
    for label, pattern in (("Early warnings", "jobs/early/*.json"), ("Doubts in reasoning", "jobs/doubts/*.json")):
        usd = sum(json.loads(p.read_text()).get("usd", 0) for p in src.glob(pattern))
        out.append({"label": label, "usd": round(usd, 4), "basis": "cost reported by omp per call, Go list price"})
    for label, key in (("jev, 9 questions", "nine"), ("jev, 47 questions", "forty_seven")):
        tokens = jev_tokens[key]
        out.append({"label": label, "usd": round(tokens * jev_tokens["usd_per_m"] / 1e6, 4),
                    "basis": f"calculation: {tokens / 1e6:.2f}M input tokens at ${jev_tokens['usd_per_m']} per 1M"})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", type=Path, default=DEFAULT_SRC)
    args = ap.parse_args()
    src = args.src

    rows = collect_attempts(src)
    old = [r for r in rows if r["strategy"] != "tested"]
    strategies = []
    for sid, name, desc in STRATEGIES:
        part = [r for r in rows if r["strategy"] == sid]
        k = sum(r["solved"] for r in part)
        strategies.append({"id": sid, "name": name, "description": desc, "solved": k, "attempts": len(part),
                           "ci95": wilson(k, len(part)), "tasks": sorted({r["task"] for r in part}),
                           "cost_usd": round(sum(r["cost_usd"] for r in part), 4)})
    pooled_k = sum(r["solved"] for r in old)

    public = json.loads((src / "public" / "pilot-4.1-tasks.json").read_text())["public_solved_of_5"]
    gap = []
    for task in TB41:
        part = [r for r in rows if r["task"] == task]
        gap.append({"task": task, "public_sol": [public[task]["sol"], 5], "public_deepseek": [public[task]["deepseek"], 5],
                    "ours": [sum(r["solved"] for r in part), len(part)]})

    sci = json.loads((src / "public" / "pilot-tasks.json").read_text())["tasks"]
    sci_names = {Path(t).name for t in sci}
    tasks = []
    for t in sorted({r["task"] for r in rows}):
        tasks.append({"id": t, "source": "Terminal-Bench 4.1" if t in TB41 else "Terminal-Bench Science 0.1" if t in sci_names else "unknown"})

    num = numbers(src)
    fit = num["early"]["fitted"]
    ours_tb = [sum(g["ours"][0] for g in gap), sum(g["ours"][1] for g in gap)]
    sol_tb = [sum(g["public_sol"][0] for g in gap), sum(g["public_sol"][1] for g in gap)]
    min_n, max_n = min(s["attempts"] for s in strategies), max(s["attempts"] for s in strategies)
    early = {
        "source": SOURCES["early"],
        "label": "solved vs failed attempt of the same task",
        "series": num["early"]["series"],
        "fitted": {**fit, "note": (f"A logistic model fitted on all 47 jev answers, leaving each task out in turn, orders "
                                   f"{fit['held']:g} of {fit['pairs']} pairs at 80% of the work. Shuffled labels reach that in "
                                   f"{fit['permutations_reaching']} of {fit['permutations']} tries.")},
        "behavior": {"source": "public/early-behavior-note.json", "note": behavior_note(src)},
        "random_band": random_band(rows),
    }

    total_spend = spend(src, num["early"]["jev_tokens"])
    doc = {
        "schema": 1,
        "kind": "study",
        "id": ID,
        "title": TITLE,
        "date": DATE,
        "version": VERSION,
        "summary": (f"DeepSeek V4.1 Flash 1214 ran {len(rows)} graded attempts on {len(tasks)} hard agent tasks in six orchestration strategies, "
                    "and was then tested as its own early-warning system, blind test writer and repairer. "
                    f"No strategy came near GPT-6.2 Sol: on the five Terminal-Bench 4.1 tasks the strategies together solved "
                    f"{ours_tb[0]} of {ours_tb[1]} attempts, Sol {sol_tb[0]} of {sol_tb[1]} on the public leaderboard. "
                    f"With {min_n} to {max_n} attempts per strategy, a gain of 10 to 15 points would not show. Sol was not run in this study."),
        "model": {"name": "DeepSeek V4.1 Flash 1214", "route": "omp 19.8.6, opencode-go/deepseek-v4.1-flash, reasoning effort max",
                  "reference": "GPT-6.2 Sol: public Terminal-Bench 4.1 leaderboard only, not run in this study"},
        "setup": {"harness": "Harbor 0.30.0, Docker", "minutes_per_attempt": 90, "usd_per_attempt": 1.5,
                  "grader": "the task's own tests, run by Harbor after the attempt"},
        "tasks": tasks,
        "strategies": strategies,
        "pooled": {"solved": pooled_k, "attempts": len(old), "ci95": wilson(pooled_k, len(old)),
                   "note": "Five strategies without the tested strategy; the tested strategy ran on 4 chosen tasks only."},
        "attempts": [{k: r[k] for k in ("task", "strategy", "solved", "tests_passed", "tests_total", "cost_usd")} for r in rows],
        "gap": {"source": "public Terminal-Bench 4.1 leaderboard (Harbor Hub data), per-task results read on 2026-12-21, 5 attempts per model and task; "
                          "tasks chosen where Sol solved at least 3 more than DeepSeek",
                "url": LEADERBOARD, "tasks": gap},
        "early": early,
        "warnings": {"source": SOURCES["warnings"], **num["warnings"]},
        "doubts": {"source": SOURCES["doubts"], **num["doubts"]},
        "checks": {"source": SOURCES["checks"], **num["checks"]},
        "tested_risk": {"source": SOURCES["tested_risk"], **num["tested_risk"]},
        "repair": {"source": "analysis/repair_score.py; one DeepSeek session per case and arm, the same check scripts before and after",
                   "arms": {"check": "Fix the result so that the failing blind checks pass.",
                            "review": "The result fails the task's tests; re-read the task and fix it. No checks shown."},
                   "cases": repair_rows(src, rows)},
        "spend": total_spend,
        "spend_total_usd": round(sum(s["usd"] for s in total_spend), 2),
        "not_published": "Task texts, solutions, agent records, model answers, warning texts, check scripts and the names of the graders' tests.",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=2, ensure_ascii=True) + "\n")
    print(f"wrote {OUT}: {len(rows)} attempts, spend ${doc['spend_total_usd']}, band {early['random_band']}")


if __name__ == "__main__":
    main()
