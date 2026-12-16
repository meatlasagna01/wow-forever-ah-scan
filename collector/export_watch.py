"""Export watchlist history to CSV files for the append-only `watch-history` backup branch.

Usage: python3 collector/export_watch.py <db_path> <out_dir>
Writes hourly/YYYY-MM.csv (item,name,snapshot,price_copper,quantity,source) and daily.csv.
"""

import csv
import json
import os
import sqlite3
import sys

db_path, out = sys.argv[1], sys.argv[2]
names = {x["id"]: x["name"] for x in json.load(open("watchlist.json", encoding="utf-8"))["items"]}
db = sqlite3.connect(db_path)
os.makedirs(os.path.join(out, "hourly"), exist_ok=True)

by_month: dict[str, list] = {}
for item, snap, price, qty, src in db.execute(
    "SELECT item, snapshot, price, quantity, source FROM watch_hourly ORDER BY snapshot, item"
):
    by_month.setdefault(snap[:7], []).append((item, names.get(item, ""), snap, price, qty, src))
for month, rows in by_month.items():
    with open(os.path.join(out, "hourly", f"{month}.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["item", "name", "snapshot", "price_copper", "quantity", "source"])
        w.writerows(rows)

with open(os.path.join(out, "daily.csv"), "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["item", "name", "day", "price_copper", "quantity"])
    for item, day, price, qty in db.execute("SELECT item, day, price, quantity FROM watch_daily ORDER BY day, item"):
        w.writerow([item, names.get(item, ""), day, price, qty])

with open(os.path.join(out, "README.md"), "w") as f:
    f.write("Backup of watchlist price history (flasks and herbs). One commit per snapshot; "
            "history is kept, never force-pushed. Prices are in copper.\n")
print(f"exported {sum(len(r) for r in by_month.values())} hourly rows in {len(by_month)} month files")
