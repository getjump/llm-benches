#!/usr/bin/env python3
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".metrics"
DB = "llm-benches"
GATE_VISITS = 150
GATE_CALLS = 10


def run(cmd):
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"{' '.join(cmd[:4])} failed: {r.stderr.strip()[-500:]}")
    return r.stdout


def d1(sql, local):
    wrangler = os.environ.get("WRANGLER", "wrangler")
    out = run([wrangler, "d1", "execute", DB, "--local" if local else "--remote", "--json", "--command", sql])
    return json.loads(out)[0]["results"]


def gh(path):
    return json.loads(run(["gh", "api", path]))


def repo_slug():
    source = json.loads((ROOT / "data" / "site.json").read_text())["source"]
    return source.rstrip("/").split("github.com/")[1]


def site(since, local):
    w = f"day >= '{since}'"
    q = lambda sql: d1(sql, local)
    totals = q(f"SELECT COUNT(*) AS views, COUNT(DISTINCT CASE WHEN entry=1 THEN day||vid END) AS visits FROM views WHERE {w}")[0]
    calls = q(
        f"SELECT COALESCE(SUM(n),0) AS n FROM hits WHERE {w} AND path LIKE '/api/%' AND (client LIKE 'cli/%' OR client='script')"
    )[0]["n"]
    return {
        "views": totals["views"],
        "visits": totals["visits"],
        "cli_and_script_api_calls": calls,
        "daily": q(
            f"SELECT day, COUNT(*) AS views, COUNT(DISTINCT CASE WHEN entry=1 THEN vid END) AS visits FROM views WHERE {w} GROUP BY day ORDER BY day"
        ),
        "referrers": q(
            f"SELECT COALESCE(ref_host,'(direct)') AS ref, COUNT(DISTINCT day||vid) AS visits FROM views WHERE entry=1 AND {w} GROUP BY ref ORDER BY visits DESC LIMIT 10"
        ),
        "pages": q(f"SELECT path, COUNT(*) AS views FROM views WHERE {w} GROUP BY path ORDER BY views DESC LIMIT 10"),
        "countries": q(
            f"SELECT COALESCE(country,'?') AS country, COUNT(DISTINCT day||vid) AS visits FROM views WHERE entry=1 AND {w} GROUP BY country ORDER BY visits DESC LIMIT 8"
        ),
        "clients": q(f"SELECT client, SUM(n) AS n FROM hits WHERE {w} GROUP BY client ORDER BY n DESC"),
        "paths": q(f"SELECT path, SUM(n) AS n FROM hits WHERE {w} AND client != 'bot' GROUP BY path ORDER BY n DESC LIMIT 10"),
    }


def github(since, today):
    repo = repo_slug()
    STATE.mkdir(exist_ok=True)
    path = STATE / "github-traffic.json"
    hist = json.loads(path.read_text()) if path.exists() else {"views": {}, "clones": {}}
    for kind in ("views", "clones"):
        for row in gh(f"repos/{repo}/traffic/{kind}")[kind]:
            hist[kind][row["timestamp"][:10]] = {"count": row["count"], "uniques": row["uniques"]}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(hist, indent=1, sort_keys=True))
    tmp.replace(path)
    referrers = gh(f"repos/{repo}/traffic/popular/referrers")
    (STATE / f"github-referrers-{today}.json").write_text(json.dumps(referrers, indent=1))
    info = gh(f"repos/{repo}")
    window = lambda kind, key: sum(v[key] for d, v in hist[kind].items() if d >= since)
    return {
        "repo": repo,
        "stars": info["stargazers_count"],
        "forks": info["forks_count"],
        "views": window("views", "count"),
        "view_uniques_daily_sum": window("views", "uniques"),
        "clones": window("clones", "count"),
        "referrers": [{"ref": r["referrer"], "count": r["count"], "uniques": r["uniques"]} for r in referrers],
        "history_days": len(hist["views"]),
    }


def report(m):
    s, g = m["site"], m.get("github")
    line = lambda k, v: print(f"{k:<34} {v}")
    print(f"llm-benches metrics {m['since']} .. {m['until']} ({m['source']})")
    line("visits (external or direct entry)", s["visits"])
    line("page views", s["views"])
    line("CLI and script API calls", s["cli_and_script_api_calls"])
    if g:
        line("GitHub stars / forks", f"{g['stars']} / {g['forks']}")
        line("GitHub views / clones in window", f"{g['views']} / {g['clones']} (history {g['history_days']} days)")
    for title, rows, k, v in (
        ("Referrers", s["referrers"], "ref", "visits"),
        ("Pages", s["pages"], "path", "views"),
        ("Countries", s["countries"], "country", "visits"),
        ("API and CLI clients", s["clients"], "client", "n"),
        ("API and CLI paths (no bots)", s["paths"], "path", "n"),
    ):
        if rows:
            print(f"\n{title}")
            for r in rows:
                print(f"  {str(r[k]):<44} {r[v]}")
    if g and g["referrers"]:
        print("\nGitHub referrers (last 14 days)")
        for r in g["referrers"]:
            print(f"  {r['ref']:<44} {r['count']} ({r['uniques']} unique)")
    gate = m["gate2"]
    print("\nGate 2 (two of four over a 7-day window)")
    for name, ok in gate["checks"].items():
        print(f"  {'pass' if ok else 'no  ' if ok is False else 'hand'}  {name}")


def main():
    ap = argparse.ArgumentParser(description="Site, API, CLI and GitHub numbers for the project gates.")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--local", action="store_true", help="read the local D1 copy from wrangler pages dev")
    ap.add_argument("--no-github", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    today = dt.datetime.now(dt.timezone.utc).date()
    since = (today - dt.timedelta(days=max(args.days, 1) - 1)).isoformat()
    m = {"since": since, "until": today.isoformat(), "source": "local" if args.local else "remote"}
    m["site"] = site(since, args.local)
    if not args.no_github:
        m["github"] = github(since, today.isoformat())
    m["gate2"] = {
        "window_days": args.days,
        "checks": {
            f"visits >= {GATE_VISITS}": m["site"]["visits"] >= GATE_VISITS,
            f"CLI and script API calls >= {GATE_CALLS}": m["site"]["cli_and_script_api_calls"] >= GATE_CALLS,
            "outside link or accepted PR": None,
            "inbound request": None,
        },
    }
    if args.json:
        print(json.dumps(m, indent=1))
    else:
        report(m)


if __name__ == "__main__":
    main()
