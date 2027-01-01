"""Build the public leveling budget site (Horde warrior and shaman) into a folder.

Usage: python3 leveling/build.py data/ah.sqlite site-leveling

Writes index.html with current prices inlined, and prices.json beside it. Prices come only from
our own Blizzard listings (bz_items, house 113, PvP Horde). The Undermine Exchange tables
(prices, watch_*, daily) must never be read here: that data is for personal use and this site is public.

prices.json holds, per item, copper amounts: [typical lowest buyout, typical 25th-percentile
price, share of the recent scans that had it listed]. "Typical" is the median of the last 72 scans.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCANS = 72
MIN_PRICED = 0.8  # refuse to build a mostly empty price list
# Every item the page can recommend, and the materials its enchants need.
IDS = [7005,1197,7955,4570,6214,12976,2194,2878,7752,9392,2815,4091,12535,13036,22384,1722,13046,2915,12784,
12975,12983,3203,13045,13017,6327,11608,13003,279260,13026,8006,3651,3654,14729,12997,13079,4068,14825,14842,1203,15991,
12645,7967,6042,252437,252453,252463,252488,2862,2863,2871,7964,12404,18262,3239,3240,3241,7965,12643,
2454,2455,2457,2458,3390,3391,3825,8949,9187,13453,13452,9206,250351,3383,250353,9179,250339,250340,250341,250329,
246948,13510,13512,3663,4592,3665,250074,13932,250068,12217,858,929,1710,3928,13446,3385,3827,6149,13443,13444,
14344,12811,11177,11178,7078,16204,11176,11137,11083,10940,16203,16202,11175,11174,11135,11134,11082,10998,
11138,11139,10978,11084,20725,12363,7909,7076,12361,249410,249425,4238,4240,4245,10050,14046,4500,
# rare and epic weapons
3194,5423,1318,13016,9486,1976,7753,2299,7730,10570,9383,870,1982,9423,13018,9480,10628,13055,943,9481,
13043,2291,10626,13059,13052,12776,647,250615,13044,13047,16039,1263,13053,13060,12790,2801,1483,2807,
1482,2256,1481,13024,7786,12974,8226,9386,1265,1602,7736,13034,869,9427,868,2164,9511,871,10623,13035,
809,13027,13014,2163,1721,810,8190,2244,12777,811,24222,13015,13006,12794,6622,14555]


def prices(db: str) -> dict:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    snaps = [r[0] for r in c.execute("SELECT snapshot FROM bz_snapshots ORDER BY snapshot DESC LIMIT ?", (SCANS,))]
    if not snaps:
        raise SystemExit("no Blizzard snapshots yet, nothing to build")
    marks = ",".join("?" * len(snaps))
    out, missing = {}, []
    for i in IDS:
        rows = c.execute(
            f"SELECT floor, p25 FROM bz_items WHERE item = ? AND snapshot IN ({marks})", (i, *snaps)
        ).fetchall()
        if rows:
            out[i] = [int(st.median(r[0] for r in rows)), int(st.median(r[1] for r in rows)),
                      round(len(rows) / len(snaps), 2)]
        else:
            missing.append(i)
    if missing:
        print("not listed lately:", *missing, file=sys.stderr)
    if len(out) < len(IDS) * MIN_PRICED:
        raise SystemExit(f"only {len(out)} of {len(IDS)} items priced, keeping the last site")
    return {"house": "US PvP Horde", "updated": snaps[0], "from": snaps[-1], "p": out}


def main() -> None:
    db = sys.argv[1] if len(sys.argv) > 1 else "data/ah.sqlite"
    out = sys.argv[2] if len(sys.argv) > 2 else "site-leveling"
    data = json.dumps(prices(db), separators=(",", ":"))
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
        page = f.read()
    page, n = re.subn(r"/\*PRICES\*/.*?/\*END\*/", lambda _: f"/*PRICES*/{data}/*END*/", page, flags=re.S)
    if n != 1:
        raise SystemExit("price marker missing from leveling/index.html")
    os.makedirs(out, exist_ok=True)
    for name, text in (("index.html", page), ("prices.json", data)):
        with open(os.path.join(out, name), "w", encoding="utf-8") as f:
            f.write(text)
    print(f"leveling site built in {out}/")


if __name__ == "__main__":
    main()
