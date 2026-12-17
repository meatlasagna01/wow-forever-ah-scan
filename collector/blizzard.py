"""Collect full auction listings for WoW Forever straight from Blizzard's Game Data API.

Blizzard publishes each Forever auction house about once an hour. Undermine Exchange gives
us the lowest price and total quantity per item; this adds what only the raw listings show:

  bz_items       per item per snapshot: listings, quantity, floor price, p25/median price,
                 units near the floor (within 5/10/20%), time-left mix, and estimated sales
                 from listings that vanished early (bought or cancelled before expiring).
                 Watchlist items kept forever; everything else BZ_RETENTION_DAYS.
  bz_listings    every individual listing for watchlist items (BZ_LISTING_DAYS), for the
                 dashboard's price-wall view.
  data/bz_prev.json.gz   previous snapshot's listings (id -> item, qty, unit, time_left),
                 needed to spot vanished listings on the next run.

Env:
  BNET_CLIENT_ID, BNET_CLIENT_SECRET   required (skips quietly when unset)
  BNET_REGION        default "us"
  BZ_RULESET         default "1"   (every ruleset id returns all 15 houses)
  BZ_HOUSE           default "113" (PvP Horde)
  AH_DB              default data/ah.sqlite
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

REGION = os.environ.get("BNET_REGION", "us")
RULESET = os.environ.get("BZ_RULESET", "1")
HOUSE = os.environ.get("BZ_HOUSE", "113")
DB_PATH = os.environ.get("AH_DB", "data/ah.sqlite")
PREV_PATH = os.path.join(os.path.dirname(DB_PATH) or ".", "bz_prev.json.gz")
RETENTION_DAYS = int(os.environ.get("BZ_RETENTION_DAYS", "10"))
LISTING_DAYS = int(os.environ.get("BZ_LISTING_DAYS", "3"))
WATCHLIST = os.environ.get("WATCHLIST", "watchlist.json")
# A listing that disappears while it still had this much time left most likely sold
# (or was cancelled). SHORT ones may simply have expired, so they're not counted.
EARLY = {"MEDIUM", "LONG", "VERY_LONG"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS bz_snapshots (
  snapshot TEXT PRIMARY KEY, fetched_at TEXT, auctions INTEGER, items INTEGER
);
CREATE TABLE IF NOT EXISTS bz_items (
  snapshot TEXT NOT NULL, item INTEGER NOT NULL,
  listings INTEGER, quantity INTEGER,
  floor INTEGER, p25 INTEGER, median INTEGER,
  qty_5 INTEGER, qty_10 INTEGER, qty_20 INTEGER,
  short INTEGER, medium INTEGER, long INTEGER, very_long INTEGER,
  sold_qty INTEGER, sold_value INTEGER, new_qty INTEGER,
  PRIMARY KEY (item, snapshot)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bz_listings (
  snapshot TEXT NOT NULL, item INTEGER NOT NULL, auction INTEGER NOT NULL,
  unit INTEGER, quantity INTEGER, time_left TEXT,
  PRIMARY KEY (item, snapshot, auction)
) WITHOUT ROWID;
"""


def token(cid: str, secret: str) -> str:
    req = urllib.request.Request(
        "https://oauth.battle.net/token",
        data=b"grant_type=client_credentials",
        headers={
            "Authorization": "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def get(path: str, tok: str) -> tuple[dict, str | None]:
    q = urllib.parse.urlencode({"namespace": f"dynamic-forever-{REGION}", "locale": "en_US"})
    req = urllib.request.Request(
        f"https://{REGION}.api.blizzard.com{path}?{q}",
        headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return json.loads(body), r.headers.get("Last-Modified")


def unit_price(a: dict) -> int | None:
    if a.get("unit_price"):
        return int(a["unit_price"])
    if a.get("buyout"):
        return int(a["buyout"]) // max(int(a.get("quantity", 1)), 1)
    return None  # bid-only listing


def weighted_pct(pairs: list[tuple[int, int]], pct: float) -> int:
    total = sum(q for _, q in pairs)
    target, run = total * pct, 0
    for p, q in pairs:
        run += q
        if run >= target:
            return p
    return pairs[-1][0]


def main() -> int:
    cid, secret = os.environ.get("BNET_CLIENT_ID"), os.environ.get("BNET_CLIENT_SECRET")
    if not cid or not secret:
        print("BNET credentials not set, skipping Blizzard listings")
        return 0
    try:
        tok = token(cid, secret)
        data, lm = get(f"/data/wow/ruleset/{RULESET}/auctions/{HOUSE}", tok)
        auctions = list(data.get("auctions") or [])
        try:  # Some houses split stackables into a commodities feed; merge it if present.
            com, _ = get(f"/data/wow/ruleset/{RULESET}/auctions/{HOUSE}/commodities", tok)
            auctions += com.get("auctions") or []
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"commodities feed: HTTP {e.code}", file=sys.stderr)
    except urllib.error.HTTPError as e:
        print(f"Blizzard API error {e.code}: {e.read()[:300]!r}", file=sys.stderr)
        return 1

    snap_dt = parsedate_to_datetime(lm) if lm else datetime.now(timezone.utc)
    snapshot = snap_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    if db.execute("SELECT 1 FROM bz_snapshots WHERE snapshot = ?", (snapshot,)).fetchone():
        print(f"bz snapshot {snapshot}: already stored, skipped")
        return 0
    if auctions:
        sample = auctions[0]
        print(f"bz sample listing keys: {sorted(sample.keys())}")

    try:
        watch = {int(x["id"]) for x in json.load(open(WATCHLIST, encoding="utf-8"))["items"]}
    except FileNotFoundError:
        watch = set()

    cur: dict[int, tuple[int, int, int | None, str]] = {}
    by_item: dict[int, list] = defaultdict(list)
    for a in auctions:
        item = a.get("item", {}).get("id")
        if item is None:
            continue
        aid, qty, up, tl = int(a["id"]), int(a.get("quantity", 1)), unit_price(a), a.get("time_left", "")
        cur[aid] = (item, qty, up, tl)
        by_item[item].append((aid, qty, up, tl))

    prev: dict[int, list] = {}
    if os.path.exists(PREV_PATH):
        with gzip.open(PREV_PATH, "rt") as f:
            prev = {int(k): v for k, v in json.load(f)["auctions"].items()}

    sold_qty: dict[int, int] = defaultdict(int)
    sold_val: dict[int, int] = defaultdict(int)
    for aid, (item, qty, up, tl) in prev.items():
        if aid not in cur and tl in EARLY:
            sold_qty[item] += qty
            sold_val[item] += qty * (up or 0)
    new_qty: dict[int, int] = defaultdict(int)
    if prev:
        for aid, (item, qty, _, _) in cur.items():
            if aid not in prev:
                new_qty[item] += qty

    rows, listing_rows = [], []
    for item, ls in by_item.items():
        priced = sorted((up, q) for _, q, up, _ in ls if up)
        if not priced:
            continue
        floor = priced[0][0]
        tl_count = defaultdict(int)
        for _, q, _, tl in ls:
            tl_count[tl] += 1
        rows.append((
            snapshot, item, len(ls), sum(q for _, q, _, _ in ls),
            floor, weighted_pct(priced, 0.25), weighted_pct(priced, 0.5),
            sum(q for p, q in priced if p <= floor * 1.05),
            sum(q for p, q in priced if p <= floor * 1.10),
            sum(q for p, q in priced if p <= floor * 1.20),
            tl_count["SHORT"], tl_count["MEDIUM"], tl_count["LONG"], tl_count["VERY_LONG"],
            sold_qty.get(item, 0) if prev else None, sold_val.get(item, 0) if prev else None,
            new_qty.get(item, 0) if prev else None,
        ))
        if item in watch:
            listing_rows += [(snapshot, item, aid, up, q, tl) for aid, q, up, tl in ls]

    now = datetime.now(timezone.utc)
    with db:
        db.executemany(f"INSERT OR REPLACE INTO bz_items VALUES ({','.join('?' * 17)})", rows)
        db.executemany("INSERT OR REPLACE INTO bz_listings VALUES (?,?,?,?,?,?)", listing_rows)
        db.execute("INSERT INTO bz_snapshots VALUES (?,?,?,?)", (snapshot, now.isoformat(), len(cur), len(rows)))
        cut = (now - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if watch:
            marks = ",".join("?" * len(watch))
            db.execute(f"DELETE FROM bz_items WHERE snapshot < ? AND item NOT IN ({marks})", (cut, *watch))
        else:
            db.execute("DELETE FROM bz_items WHERE snapshot < ?", (cut,))
        lcut = (now - timedelta(days=LISTING_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        db.execute("DELETE FROM bz_listings WHERE snapshot < ?", (lcut,))
    with gzip.open(PREV_PATH, "wt") as f:
        json.dump({"snapshot": snapshot, "auctions": {str(k): v for k, v in cur.items()}}, f, separators=(",", ":"))
    open(os.path.join(os.path.dirname(DB_PATH) or ".", "changed"), "w").close()
    print(f"bz snapshot {snapshot}: stored {len(cur)} listings across {len(rows)} items"
          f"{'' if prev else ' (first run: sales estimates start next snapshot)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
