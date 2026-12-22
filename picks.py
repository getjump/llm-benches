"""Model picks per kind of work: the best result, the models the data cannot separate from it, and the cheapest of them."""

import math
import re

SCHEMA = 1
Z95 = 1.96
MIN_MODELS = 5

COMMON = [
    "A tie means the data does not show a difference. It does not prove that the models are equal.",
    "With many models in a table, the top score is partly luck. Test two or three candidates on your own work.",
]
TASKS = [
    {
        "id": "coding-agent", "name": "Coding agents", "hint": "An agent that works in a terminal: edits code, runs commands, fixes systems",
        "bench": "terminal-bench", "version": "4.1", "benchmark": "Terminal-Bench 4.1", "measure": "Tasks solved", "unit": "percent",
        "cost_kind": "usd_per_solved", "cost_label": "Bill per solved task",
        "test": "Difference of two solve rates with a 95% interval, treating the attempts as independent. All models ran the same tasks, so the real uncertainty on these tasks is somewhat smaller and a few ties may be real differences.",
        "caveats": [
            "The score belongs to a model together with its agent program and reasoning level. Different vendors use different programs.",
            "The tasks are terminal work. The result may not carry over to your repository.",
            "The public table also has routers and older models. This list has only the models this site tracks.",
        ],
    },
    {
        "id": "security-fix", "name": "Fix security bugs", "hint": "Find and fix one bug in given code, without false alarms",
        "bench": "secfix", "benchmark": "Security fix benchmark v2, main run", "measure": "F1", "unit": "f1",
        "cost_kind": "usd_per_accepted_fix", "cost_label": "Bill per accepted fix",
        "test": "Bootstrap over cases, 4,000 draws per model, 95% interval of the F1 difference.",
        "caveats": ["Our own run with thinking turned off. A model with thinking on can do better and costs more."],
    },
    {
        "id": "hard-questions", "name": "Hard science questions", "hint": "Graduate-level questions in physics, chemistry and biology, without tools",
        "bench": "gpqa-diamond", "version": "Epoch", "benchmark": "GPQA Diamond by Epoch AI", "measure": "Correct answers", "unit": "percent",
        "cost_kind": "list_price", "cost_label": "List price, 1M in + 3M out",
        "test": "Difference of two scores with a 95% interval from the standard errors that Epoch AI publishes.",
        "caveats": [
            "The best models answer almost everything here, so this benchmark no longer separates them.",
            "The list price does not show how many tokens a model spends on thinking.",
        ],
    },
    {
        "id": "chat", "name": "Chat answers people prefer", "hint": "People vote for one of two anonymous answers",
        "bench": "lmarena-text", "benchmark": "LMArena Text", "measure": "Rating", "unit": "elo",
        "cost_kind": "list_price", "cost_label": "List price, 1M in + 3M out",
        "test": "Difference of two ratings with a 95% interval from the intervals that LMArena publishes, treated as independent.",
        "caveats": ["Votes show what people like. They do not show whether the answer is correct."],
    },
]
NOT_COVERED = [
    {"id": "classification", "name": "Classification and routing", "why": "The public tables of decision models have no error intervals, so ties cannot be computed. Scores and prices are on the Decision models page.", "see": "/decisions/"},
    {"id": "tool-calling", "name": "Tool calling", "why": "No table with a sample size and terms that let us republish it."},
    {"id": "data-extraction", "name": "Data extraction", "why": "No table with a sample size and terms that let us republish it."},
    {"id": "long-documents", "name": "Long documents", "why": "No table with a sample size and terms that let us republish it."},
    {"id": "code-review", "name": "Code review", "why": "The security fix benchmark covers one part of it. We have no data on review in general.", "see": "/benchmarks/secfix-v2/"},
    {"id": "translation", "name": "Translation", "why": "No data on this site."},
    {"id": "writing", "name": "Writing", "why": "No data on this site beyond the chat votes."},
    {"id": "images", "name": "Images as input", "why": "No data on this site."},
]


def standard_error(row):
    if row.get("trials"):
        n = row["trials"] + 2
        p = (row["solved"] + 1) / n
        return 100 * math.sqrt(p * (1 - p) / n)
    note = row.get("notes") or ""
    m = re.search(r"stderr ([\d.]+)", note)
    if m and float(m[1]) > 0:
        return float(m[1])
    m = re.search(r"95% CI ([\d.]+)-([\d.]+)", note)
    return (float(m[2]) - float(m[1])) / (2 * Z95) if m else None


def tied(a, b):
    """True or False when the data decides, None when there is no error estimate."""
    if "tied_with" in a:
        return b["id"] in a["tied_with"]
    if a.get("se") is None or b.get("se") is None:
        return None
    return abs(a["score"] - b["score"]) <= Z95 * math.hypot(a["se"], b["se"])


def cost_front(rows):
    front, best = [], None
    for r in sorted((r for r in rows if r["cost_usd"] is not None), key=lambda r: (r["cost_usd"], -r["score"])):
        if best is None or r["score"] > best:
            front.append(r["id"])
            best = r["score"]
    return front


def summarize(task, rows):
    rows = sorted(rows, key=lambda r: (-r["score"], r["cost_usd"] if r["cost_usd"] is not None else math.inf, r["id"]))
    best = rows[0]
    group = [r for r in rows if r is best or tied(best, r)]
    priced = [r for r in group if r["cost_usd"] is not None]
    cheapest = min(priced, key=lambda r: (r["cost_usd"], -r["score"])) if priced else None
    return {
        **{k: task[k] for k in ("id", "name", "hint", "benchmark", "measure", "unit", "cost_kind", "cost_label", "test")},
        "caveats": task["caveats"] + COMMON,
        "status": "tie" if len(group) > 1 else "clear",
        "best": best["id"], "tied": [r["id"] for r in group], "cheapest_tied": cheapest["id"] if cheapest else None,
        "cost_front": cost_front(rows), "rows": rows,
    }


def table_rows(task, scores, models):
    by_name = {m["model"]: m for m in models}
    picked = {}
    for r in scores:
        if r["bench"] != task["bench"] or (task.get("version") and r["version"] != task["version"]) or r["model"] not in by_name:
            continue
        if standard_error(r) is None:
            continue
        if r["model"] not in picked or r["score"] > picked[r["model"]]["score"]:
            picked[r["model"]] = r
    out = []
    for name, r in picked.items():
        m = by_name[name]
        bill = r["cost_usd"] / r["solved"] if r.get("cost_usd") and r.get("solved") else None
        out.append({
            "id": m["id"], "model": name, "vendor": m["vendor"], "openrouter": m["openrouter"],
            "score": r["score"], "se": round(standard_error(r), 3), "trials": r.get("trials"), "solved": r.get("solved"),
            "cost_usd": round(bill, 4) if bill else m["price"]["blended_usd"] if task["cost_kind"] == "list_price" else None,
            "setup": r.get("variant"), "source_url": r["source_url"],
        })
    return out


def secfix_rows(arm, pairs, models, base):
    by_name = {m["model"]: m for m in models}
    done = [m for m in arm["models"] if m["complete"]]
    ties = {m["id"]: [] for m in done}
    for entries in pairs.values():
        for e in entries:
            if e["arm"] is arm and e["test"]["verdict"] == "tie":
                ties[e["a"]["id"]].append(e["b"]["id"])
                ties[e["b"]["id"]].append(e["a"]["id"])
    out = []
    for m in done:
        info = by_name.get(m["name"]) or {}
        out.append({
            "id": m["id"], "model": m["name"], "vendor": info.get("vendor"), "openrouter": info.get("openrouter"),
            "score": round(m["recon"]["f1"], 4), "se": None, "trials": None, "solved": m["recon"]["confirmed"],
            "cost_usd": m["derived"]["cost_per_accepted_fix_usd"], "setup": "thinking off, OpenRouter",
            "source_url": f"{base}/models/{m['id']}/#run-{arm['id']}", "tied_with": sorted(ties[m["id"]]),
        })
    return out


def picks_doc(scores, models, bench, pairs, base, version, generated):
    tasks = []
    for task in TASKS:
        rows = secfix_rows(bench["arms"][0], pairs, models, base) if task["bench"] == "secfix" else table_rows(task, scores, models)
        if len(rows) >= MIN_MODELS:
            tasks.append(summarize(task, rows))
    return {
        "schema": SCHEMA, "version": version, "generated_at": generated, "page": f"{base}/pick/",
        "how_to_read": "best has the highest score. tied lists best and every model whose difference from it is within the 95% interval. cheapest_tied is the lowest cost in that list. cost_front lists, from cheap to expensive, the models that no cheaper model beats. status is tie or clear.",
        "license": "Picks: CC BY 4.0. Scores stay under their publishers' terms; each row links its source.",
        "tasks": tasks, "not_covered": NOT_COVERED,
    }
