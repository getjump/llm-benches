#!/usr/bin/env python3
import argparse
import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "https://openrouter.ai/api/v1/models"


def per_million(x):
    return None if x in (None, "") else round(float(x) * 1_000_000, 6)


def split_name(full):
    vendor, sep, name = (full or "").partition(": ")
    return (vendor, name) if sep else (None, full)


def main():
    ap = argparse.ArgumentParser(description="Snapshot the OpenRouter model list with list prices")
    ap.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--from-file", help="use a saved copy of the OpenRouter model list instead of fetching it")
    args = ap.parse_args()
    if args.from_file:
        listing = json.loads(Path(args.from_file).read_text())
    else:
        with urllib.request.urlopen(SOURCE, timeout=60) as r:
            listing = json.load(r)
    models = {}
    for m in sorted(listing["data"], key=lambda m: m["id"]):
        p = m.get("pricing", {})
        inp, out = per_million(p.get("prompt")), per_million(p.get("completion"))
        if inp is None or out is None or inp < 0 or out < 0:
            continue
        vendor, name = split_name(m.get("name"))
        models[m["id"]] = {
            "name": name,
            "vendor": vendor,
            "canonical_slug": m.get("canonical_slug"),
            "input_usd_per_m": inp,
            "output_usd_per_m": out,
            "context": m.get("context_length"),
        }
    out = ROOT / "data" / "external" / f"openrouter-{args.date}.json"
    doc = {
        "source": SOURCE,
        "date": args.date,
        "note": "OpenRouter model list on the snapshot date: display name, vendor and list prices in USD per million tokens.",
        "models": models,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1) + "\n")
    print(f"wrote {out} ({len(models)} priced models of {len(listing['data'])})")


if __name__ == "__main__":
    main()
