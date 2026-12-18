"""Compare our auction house with the other WoW Forever auction houses (Blizzard Game Data API).

Blizzard's API serves every Forever auction house (Alliance, Horde and neutral, for each rule set),
not just ours. Prices often move on a busier house first, so the other houses are an early warning,
and a big gap between houses shows where an item is cheap.

Only watchlist items are kept, as one row per house, item and snapshot:
  bz_houses          house id -> name (from the API's index)
  bz_xah_snapshots   house, snapshot (Last-Modified), fetched_at
  bz_xah             snapshot, house, item, listings, quantity, floor, median
Rows are kept XAH_RETENTION_DAYS.

Runs right after collector/blizzard.py, only when our house had a new snapshot (the workflow checks).
Houses are fetched oldest-first within a time budget (XAH_BUDGET_S), so a slow run never blocks
the rest of the workflow and the houses it skipped come first next time.

Env:
  BNET_CLIENT_ID, BNET_CLIENT_SECRET   required (skips quietly when unset)
  BNET_REGION     default "us"
  BZ_RULESET      default "1"
  BZ_HOUSE        default "113" (ours, skipped here: blizzard.py stores it in full)
  XAH_HOUSES      optional comma-separated house ids, used if the index can't be read
  XAH_BUDGET_S    default 120
  XAH_RETENTION_DAYS  default 30
  AH_DB           default data/ah.sqlite
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from blizzard import token, unit_price, weighted_pct  # noqa: E402

REGION = os.environ.get("BNET_REGION", "us")
RULESET = os.environ.get("BZ_RULESET", "1")
HOUSE = int(os.environ.get("BZ_HOUSE", "113"))
DB_PATH = os.environ.get("AH_DB", "data/ah.sqlite")
WATCHLIST = os.environ.get("WATCHLIST", "watchlist.json")
BUDGET = float(os.environ.get("XAH_BUDGET_S", "120"))
RETENTION_DAYS = int(os.environ.get("XAH_RETENTION_DAYS", "30"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS bz_houses (house INTEGER PRIMARY KEY, name TEXT, seen_at TEXT);
CREATE TABLE IF NOT EXISTS bz_xah_snapshots (
  house INTEGER NOT NULL, snapshot TEXT NOT NULL, fetched_at TEXT, auctions INTEGER,
  PRIMARY KEY (house, snapshot)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bz_xah (
  snapshot TEXT NOT NULL, house INTEGER NOT NULL, item INTEGER NOT NULL,
  listings INTEGER, quantity INTEGER, floor INTEGER, median INTEGER,
  PRIMARY KEY (item, house, snapshot)
) WITHOUT ROWID;
"""


def get(path: str, tok: str, since: str | None = None) -> tuple[dict | None, str | None]:
    """GET an API path. Returns (None, None) when the house hasn't changed since `since`."""
    q = urllib.parse.urlencode({"namespace": f"dynamic-forever-{REGION}", "locale": "en_US"})
    headers = {"Authorization": f"Bearer {tok}", "Accept-Encoding": "gzip"}
    if since:
        headers["If-Modified-Since"] = format_datetime(
            datetime.fromisoformat(since.replace("Z", "+00:00")), usegmt=True)
    req = urllib.request.Request(f"https://{REGION}.api.blizzard.com{path}?{q}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return json.loads(body), r.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, None
        raise


def parse_index(data: dict) -> dict[int, str]:
    """House ids and names from the auctions index. Accepts the shapes Blizzard uses for Classic
    ({"auctions": [{"id": 2, "name": "Alliance Auction House", "key": {...}}]}) and close variants."""
    out: dict[int, str] = {}
    for h in data.get("auctions") or data.get("auction_houses") or []:
        hid = h.get("id")
        if hid is None and isinstance(h.get("key"), dict):
            href = h["key"].get("href", "")
            tail = href.split("?")[0].rstrip("/").split("/")[-1]
            hid = int(tail) if tail.isdigit() else None
        if hid is not None:
            name = h.get("name")
            if isinstance(name, dict):  # localized name objects
                name = name.get("en_US") or next(iter(name.values()), None)
            # Several houses share a name ("Alliance Auction House"), so keep the id in it.
            out[int(hid)] = f"{name} {hid}" if name else f"House {hid}"
    return out


def aggregate(auctions: list, watch: set[int]) -> dict[int, tuple]:
    by_item: dict[int, list] = defaultdict(list)
    for a in auctions:
        item = (a.get("item") or {}).get("id")
        if item in watch:
            by_item[item].append((unit_price(a), int(a.get("quantity", 1))))
    out = {}
    for item, ls in by_item.items():
        priced = sorted((p, q) for p, q in ls if p)
        if priced:
            out[item] = (len(ls), sum(q for _, q in ls), priced[0][0], weighted_pct(priced, 0.5))
    return out


def main() -> int:
    cid, secret = os.environ.get("BNET_CLIENT_ID"), os.environ.get("BNET_CLIENT_SECRET")
    if not cid or not secret:
        print("BNET credentials not set, skipping other auction houses")
        return 0
    try:
        watch = {int(x["id"]) for x in json.load(open(WATCHLIST, encoding="utf-8"))["items"]}
    except FileNotFoundError:
        print("no watchlist, nothing to compare")
        return 0
    start = time.monotonic()
    tok = token(cid, secret)
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    now = datetime.now(timezone.utc)

    houses: dict[int, str] = {}
    try:
        idx, _ = get(f"/data/wow/ruleset/{RULESET}/auctions/index", tok)
        houses = parse_index(idx or {})
        if not houses:
            print(f"auction index had no houses; keys were {sorted((idx or {}).keys())}", file=sys.stderr)
    except (urllib.error.URLError, ValueError) as e:
        print(f"auction index unavailable: {e}", file=sys.stderr)
    if not houses:
        houses = {int(h): f"House {h}" for h in os.environ.get("XAH_HOUSES", "").split(",") if h.strip().isdigit()}
    if not houses:
        print("no other auction houses known (set XAH_HOUSES to a list of house ids)")
        return 0
    with db:
        db.executemany("INSERT OR REPLACE INTO bz_houses VALUES (?,?,?)",
                       [(h, n, now.isoformat()) for h, n in houses.items()])
    print(f"auction houses: {', '.join(f'{h} {n}' for h, n in sorted(houses.items()))}")

    last = dict(db.execute("SELECT house, MAX(snapshot) FROM bz_xah_snapshots GROUP BY house").fetchall())
    order = sorted((h for h in houses if h != HOUSE), key=lambda h: last.get(h) or "")
    fetched = unchanged = 0
    skipped = []
    for h in order:
        if time.monotonic() - start > BUDGET:
            skipped.append(h)
            continue
        try:
            data, lm = get(f"/data/wow/ruleset/{RULESET}/auctions/{h}", tok, last.get(h))
        except (urllib.error.URLError, ValueError, TimeoutError) as e:
            print(f"house {h}: {e}", file=sys.stderr)
            continue
        if data is None:
            unchanged += 1
            continue
        snap = (parsedate_to_datetime(lm) if lm else now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if snap == last.get(h):
            unchanged += 1
            continue
        auctions = list(data.get("auctions") or [])
        try:  # Stackables (herbs, flasks, potions) are in a separate commodities feed, as for our house.
            com, _ = get(f"/data/wow/ruleset/{RULESET}/auctions/{h}/commodities", tok)
            auctions += (com or {}).get("auctions") or []
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"house {h} commodities: HTTP {e.code}", file=sys.stderr)
        except (urllib.error.URLError, ValueError, TimeoutError) as e:
            print(f"house {h} commodities: {e}", file=sys.stderr)
        rows = aggregate(auctions, watch)
        if auctions and not rows:
            ids = {str((x.get("item") or {}).get("id")) for x in auctions[:5000]}
            print(f"house {h}: no watchlist items matched; sample listing {json.dumps(auctions[0])[:300]}; "
                  f"{len(ids)} distinct item ids in the first 5000, e.g. {sorted(ids)[:5]}", file=sys.stderr)
        with db:
            db.executemany("INSERT OR REPLACE INTO bz_xah VALUES (?,?,?,?,?,?,?)",
                           [(snap, h, i, *v) for i, v in rows.items()])
            db.execute("INSERT OR REPLACE INTO bz_xah_snapshots VALUES (?,?,?,?)",
                       (h, snap, now.isoformat(), len(auctions)))
        fetched += 1
        print(f"house {h} ({houses[h]}): {len(auctions)} listings, {len(rows)} watchlist items, snapshot {snap}")
    cut = (now - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db:
        db.execute("DELETE FROM bz_xah WHERE snapshot < ?", (cut,))
        db.execute("DELETE FROM bz_xah_snapshots WHERE snapshot < ?", (cut,))
    if fetched:
        open(os.path.join(os.path.dirname(DB_PATH) or ".", "xah_changed"), "w").close()
    print(f"other houses: {fetched} new, {unchanged} unchanged, {len(skipped)} left for next run "
          f"({time.monotonic() - start:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
