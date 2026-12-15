"""Build the static dashboard from the collector's SQLite database.

Output (in OUT_DIR, default "site/"):
  index.html, app.js, style.css, vendor/   copied from dashboard/static
  data/index.json                          one row per item seen in the last 7 days, with flip metrics
  data/items/<bucket>.json                 hourly + daily history, items grouped by item_id % BUCKETS

Flip metrics (prices in copper):
  med7 / med30     median hourly price over the last 7 / 30 days
  discount         1 - price / med7   (positive = cheaper than usual)
  sold_day         estimated units sold per day: sum of drops in listed quantity between
                   consecutive snapshots over the last 7 days, divided by days covered.
                   Drops also include cancels and expiries, so treat it as an upper bound.
  presence         share of last-7-day snapshots where the item was listed
  score            discount * log10(1 + sold_day), only when med7 has >= MIN_SAMPLES points

Usage: python3 dashboard/build.py [db_path] [out_dir]
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BUCKETS = 100
MIN_SAMPLES = 24
REGION_LABEL = "US · WoW Forever · PvP · Horde"


def iso_to_epoch(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def main() -> int:
    db_path = sys.argv[1] if len(sys.argv) > 1 else "data/ah.sqlite"
    out = sys.argv[2] if len(sys.argv) > 2 else "site"
    names = json.load(open(os.path.join(HERE, "names.json"), encoding="utf-8"))

    if os.path.exists(out):
        shutil.rmtree(out)
    shutil.copytree(os.path.join(HERE, "static"), out)
    os.makedirs(os.path.join(out, "data", "items"))

    db = sqlite3.connect(db_path)
    snaps = [r[0] for r in db.execute("SELECT snapshot FROM snapshots ORDER BY snapshot")]
    if not snaps:
        print("no snapshots yet", file=sys.stderr)
        return 1
    latest = snaps[-1]
    now = datetime.fromisoformat(latest.replace("Z", "+00:00"))
    cut7 = (now - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    snaps7 = [s for s in snaps if s >= cut7]

    hourly: dict[int, list[tuple[str, int, int]]] = defaultdict(list)
    for item, snap, price, qty in db.execute(
        "SELECT item, snapshot, price, quantity FROM prices ORDER BY item, snapshot"
    ):
        hourly[item].append((snap, price, qty))

    daily: dict[int, list] = defaultdict(list)
    for row in db.execute(
        "SELECT item, day, open, high, low, close, avg_qty FROM daily ORDER BY item, day"
    ):
        daily[row[0]].append([row[1], row[2], row[3], row[4], row[5], round(row[6], 1)])

    rows = []
    buckets: dict[int, dict] = defaultdict(dict)
    for item, series in hourly.items():
        recent = [x for x in series if x[0] >= cut7]
        if not recent:
            continue
        last_snap, price, qty = series[-1]
        listed_now = last_snap == latest

        prices7 = [p for _, p, _ in recent]
        cut30 = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")
        prices30 = [p for s, p, _ in series if s >= cut30]
        med7 = statistics.median(prices7)
        med30 = statistics.median(prices30)

        # Estimated sales: quantity drops between consecutive snapshots (missing = 0 listed).
        sold = 0
        prev_q = None
        by_snap = {s: q for s, _, q in recent}
        for s in snaps7:
            q = by_snap.get(s, 0)
            if prev_q is not None and q < prev_q:
                sold += prev_q - q
            prev_q = q
        span_days = max((iso_to_epoch(snaps7[-1]) - iso_to_epoch(snaps7[0])) / 86400, 1 / 24)
        sold_day = sold / span_days if len(snaps7) > 1 else None

        discount = (1 - price / med7) if listed_now and med7 else None
        score = None
        if discount is not None and sold_day is not None and len(prices7) >= MIN_SAMPLES:
            score = discount * math.log10(1 + sold_day)

        meta = names.get(str(item))
        rows.append({
            "id": item,
            "n": meta[0] if meta else None,
            "q": meta[1] if meta else None,
            "c": meta[2] if meta else None,
            "sc": meta[3] if meta else None,
            "price": price if listed_now else None,
            "qty": qty if listed_now else 0,
            "last": price,
            "med7": round(med7),
            "med30": round(med30),
            "low30": min(prices30),
            "high30": max(prices30),
            "disc": round(discount, 4) if discount is not None else None,
            "sold": round(sold_day, 1) if sold_day is not None else None,
            "pres": round(len(recent) / len(snaps7), 3),
            "score": round(score, 4) if score is not None else None,
            "n7": len(prices7),
        })
        buckets[item % BUCKETS][item] = {
            "h": [[iso_to_epoch(s), p, q] for s, p, q in series],
            "d": daily.get(item, []),
        }

    index = {
        "label": REGION_LABEL,
        "latest": latest,
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "snapshots": len(snaps),
        "snapshots7": len(snaps7),
        "first": snaps[0],
        "buckets": BUCKETS,
        "items": rows,
    }
    with open(os.path.join(out, "data", "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, separators=(",", ":"), ensure_ascii=False)
    for b in range(BUCKETS):
        with open(os.path.join(out, "data", "items", f"{b}.json"), "w") as f:
            json.dump(buckets.get(b, {}), f, separators=(",", ":"))
    print(f"built {len(rows)} items from {len(snaps)} snapshots (latest {latest}) into {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
