"""Collect WoW Forever auction house snapshots from the Undermine Exchange API.

One API call per run (realm items summary, 3 points). A run is a no-op when the
latest snapshot is already stored, so polling more often than the hourly
Blizzard snapshot only costs a few API points.

Storage is a single SQLite file:
  snapshots(snapshot TEXT PK, last_updated TEXT, fetched_at TEXT, item_count INT)
  prices(snapshot TEXT, item INT, price INT, quantity INT)   -- hourly rows, items on sale only
  daily(day TEXT, item INT, open, high, low, close, avg_qty, max_qty, min_qty, samples)
Hourly rows older than RETENTION_DAYS are rolled into `daily` and pruned, which
keeps the file small enough to live in a git branch.

Env:
  UE_API_KEY      required, your Undermine Exchange API key
  UE_REGION       default "usf" (US, WoW Forever)
  UE_RULESET      default "pvp-horde"
  AH_DB           default "data/ah.sqlite"
  RETENTION_DAYS  default 30
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.undermine.exchange"
REGION = os.environ.get("UE_REGION", "usf")
RULESET = os.environ.get("UE_RULESET", "pvp-horde")
DB_PATH = os.environ.get("AH_DB", "data/ah.sqlite")
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
WATCHLIST = os.environ.get("WATCHLIST", "watchlist.json")

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
  snapshot TEXT PRIMARY KEY,
  last_updated TEXT,
  fetched_at TEXT,
  item_count INTEGER
);
CREATE TABLE IF NOT EXISTS prices (
  snapshot TEXT NOT NULL,
  item INTEGER NOT NULL,
  price INTEGER NOT NULL,
  quantity INTEGER NOT NULL,
  PRIMARY KEY (item, snapshot)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS prices_snapshot ON prices(snapshot);
CREATE TABLE IF NOT EXISTS watch_hourly (
  item INTEGER NOT NULL,
  snapshot TEXT NOT NULL,
  price INTEGER NOT NULL,
  quantity INTEGER NOT NULL,
  source TEXT NOT NULL,            -- 'scan' (our snapshot) or 'api' (refilled from hourly history)
  PRIMARY KEY (item, snapshot)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS watch_daily (
  item INTEGER NOT NULL,
  day TEXT NOT NULL,
  price INTEGER,
  quantity INTEGER,
  PRIMARY KEY (item, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS daily (
  day TEXT NOT NULL,
  item INTEGER NOT NULL,
  open INTEGER, high INTEGER, low INTEGER, close INTEGER,
  avg_qty REAL, max_qty INTEGER, min_qty INTEGER,
  samples INTEGER,
  PRIMARY KEY (item, day)
) WITHOUT ROWID;
"""


def api_get(path: str, key: str) -> dict:
    req = urllib.request.Request(
        API + path,
        headers={
            "Authorization": f"ApiKey {key}",
            "Accept-Encoding": "gzip",
            "User-Agent": "personal-ah-collector/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return json.loads(body)


def store(db: sqlite3.Connection, payload: dict) -> bool:
    result = payload["result"]
    snapshot = result["snapshot"]
    if db.execute("SELECT 1 FROM snapshots WHERE snapshot = ?", (snapshot,)).fetchone():
        return False
    rows = [
        (snapshot, int(r["item"]), int(r["price"]), int(r["quantity"]))
        for r in result["items"].values()
        if r.get("quantity", 0) > 0
    ]
    with db:
        db.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?)", rows)
        db.execute(
            "INSERT INTO snapshots VALUES (?,?,?,?)",
            (snapshot, result.get("lastUpdated"), datetime.now(timezone.utc).isoformat(), len(rows)),
        )
    return True


def load_watchlist() -> list[int]:
    try:
        with open(WATCHLIST, encoding="utf-8") as f:
            return [int(x["id"]) for x in json.load(f)["items"]]
    except FileNotFoundError:
        return []


def store_watch(db: sqlite3.Connection, payload: dict, watch: list[int]) -> None:
    """Record every watchlist item in this snapshot, including quantity 0 when not listed."""
    result = payload["result"]
    snapshot = result["snapshot"]
    items = result["items"]
    rows = []
    for item in watch:
        r = items.get(str(item))
        if r:
            rows.append((item, snapshot, int(r["price"]), int(r.get("quantity", 0)), "scan"))
        else:
            last = db.execute(
                "SELECT price FROM watch_hourly WHERE item = ? ORDER BY snapshot DESC LIMIT 1", (item,)
            ).fetchone()
            if last:
                rows.append((item, snapshot, last[0], 0, "scan"))
    with db:
        db.executemany("INSERT OR REPLACE INTO watch_hourly VALUES (?,?,?,?,?)", rows)


def refill_watch(db: sqlite3.Connection, key: str, watch: list[int]) -> None:
    """Fill gaps from the API's ~14-day hourly history and full daily history (3 points per call).

    Runs on every new snapshot, so as long as any run succeeds within 14 days, no hour is lost.
    Daily history is fetched once per UTC day.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    row = db.execute("SELECT v FROM meta WHERE k = 'watch_daily_fetched'").fetchone()
    do_daily = not row or row[0] != today
    have_daily = {r[0] for r in db.execute("SELECT DISTINCT item FROM watch_daily")}
    added = 0
    for item in watch:
        try:
            h = api_get(f"/v1/realm/{REGION}/{RULESET}/items/{item}/hourly.json", key)["result"]["hourly"]
            with db:
                cur = db.executemany(
                    "INSERT OR IGNORE INTO watch_hourly VALUES (?,?,?,?, 'api')",
                    [(item, x["snapshot"], int(x["price"]), int(x.get("quantity", 0))) for x in h],
                )
                added += cur.rowcount
            if do_daily or item not in have_daily:
                d = api_get(f"/v1/realm/{REGION}/{RULESET}/items/{item}/daily.json", key)["result"]["daily"]
                with db:
                    db.executemany(
                        "INSERT OR REPLACE INTO watch_daily VALUES (?,?,?,?)",
                        [(item, x["day"], int(x["price"]), int(x.get("quantity", 0))) for x in d],
                    )
        except (urllib.error.URLError, KeyError, ValueError) as e:
            print(f"watchlist refill failed for {item}: {e}", file=sys.stderr)
    if do_daily:
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('watch_daily_fetched', ?)", (today,))
    print(f"watchlist: refilled {added} hourly rows{' + daily history' if do_daily else ''}")


def rollup_and_prune(db: sqlite3.Connection) -> None:
    """Roll complete UTC days into `daily`, then drop hourly rows past retention."""
    today = datetime.now(timezone.utc).date().isoformat()
    with db:
        db.execute(
            """
            INSERT OR REPLACE INTO daily
            SELECT day, item,
                   (SELECT price FROM prices p2 WHERE p2.item = g.item AND substr(p2.snapshot,1,10) = g.day
                     ORDER BY p2.snapshot ASC LIMIT 1),
                   MAX(price), MIN(price),
                   (SELECT price FROM prices p3 WHERE p3.item = g.item AND substr(p3.snapshot,1,10) = g.day
                     ORDER BY p3.snapshot DESC LIMIT 1),
                   AVG(quantity), MAX(quantity), MIN(quantity), COUNT(*)
            FROM (SELECT substr(snapshot,1,10) AS day, item, price, quantity FROM prices) g
            WHERE day < ? AND NOT EXISTS (SELECT 1 FROM daily d WHERE d.day = g.day AND d.item = g.item)
            GROUP BY day, item
            """,
            (today,),
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
        db.execute("DELETE FROM prices WHERE snapshot < ?", (cutoff,))
        db.execute("DELETE FROM snapshots WHERE snapshot < ?", (cutoff,))


def mark_changed() -> None:
    """Tell later workflow steps that the database changed and needs saving and rebuilding."""
    open(os.path.join(os.path.dirname(DB_PATH) or ".", "changed"), "w").close()


def main() -> int:
    key = os.environ.get("UE_API_KEY")
    if not key:
        print("UE_API_KEY is not set", file=sys.stderr)
        return 2
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    try:
        payload = api_get(f"/v1/realm/{REGION}/{RULESET}/items.json", key)
    except urllib.error.HTTPError as e:
        print(f"API error {e.code}: {e.read()[:300]!r}", file=sys.stderr)
        return 1
    new = store(db, payload)
    snap = payload["result"]["snapshot"]
    print(f"snapshot {snap}: {'stored' if new else 'already stored, skipped'}")
    watch = load_watchlist()
    if new and watch:
        store_watch(db, payload, watch)
        refill_watch(db, key, watch)
    elif watch and set(watch) - {r[0] for r in db.execute("SELECT DISTINCT item FROM watch_hourly")}:
        # Items newly added to the watchlist: backfill right away, even without a new snapshot.
        store_watch(db, payload, watch)
        refill_watch(db, key, watch)
        print("watchlist backfilled")
        mark_changed()
    if new:
        mark_changed()
        rollup_and_prune(db)
        db.execute("VACUUM")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
