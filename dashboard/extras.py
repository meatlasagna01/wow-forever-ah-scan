"""Extra per-item data for the dashboard and alerts: material cost, other auction houses, Auctionator.

Called by build.py after the item rows are built. Adds to each index row:
  mat  {"cost", "r" (price / material cost now), "r7" (same from 7-day medians), "dump"}   recipes.json items
  xah  {"vs" (our median / other houses' median), "o6", "m6" (6h move, others / ours), "lead",
        "cheap" (cheapest other house name), "cheap_floor"}                     watchlist items
  ad   {"p" (lowest price in your last Auctionator scan), "day"}
and to each item's history bucket:
  x    [[house name, floor, quantity, median, snapshot epoch], ...]   latest per other house
  ad   [[day epoch, low, high, available], ...]                          your Auctionator scans
  po   [[time, price, quantity], ...]                                    your posted auctions
Returns a summary dict written to data/extras.json (addon.recent: newest posts, [[item, time, price, quantity], ...]).
"""

from __future__ import annotations

import bisect
import json
import os
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
LEAD_MIN = 10.0  # other houses moved at least this much (%) in 6h ...
LEAD_LAG = 0.5   # ... while ours moved less than half as much


def epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def has(db: sqlite3.Connection, table: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone())


def material_costs(rows: list[dict]) -> int:
    try:
        recipes = json.load(open(os.path.join(HERE, "..", "recipes.json"), encoding="utf-8"))["recipes"]
    except FileNotFoundError:
        return 0
    price = {r["id"]: r.get("price") or r.get("last") for r in rows}
    med7 = {r["id"]: r.get("med7") for r in rows}
    by_id = {r["id"]: r for r in rows}
    n = 0
    for out_id, rec in recipes.items():
        r = by_id.get(int(out_id))
        if not r:
            continue
        cost, cost7, miss = 0, 0, []
        for m, cnt in rec["mats"].items():
            p, p7 = price.get(int(m)), med7.get(int(m))
            if p and p7:
                cost += p * cnt
                cost7 += p7 * cnt
            else:
                miss.append(int(m))
        if cost and not miss:
            mine = r.get("price") or r.get("last")
            ratio = round(mine / cost, 3) if mine else None
            usual = round(r["med7"] / cost7, 3) if r.get("med7") else None
            # Many potions always sell under material cost (farmed herbs), so "dumped" means under
            # material cost AND clearly cheaper relative to its materials than over the last 7 days.
            dump = bool(ratio and usual and ratio <= 0.9 and ratio <= 0.85 * usual)
            r["mat"] = {"cost": cost, "r": ratio, "r7": usual, "dump": dump}
            n += 1
    return n


def _series_at(series: tuple[list[float], list], t: float, tol: float = 2 * 3600) -> int | None:
    """Value at or just before t (within tol). series = (sorted times, values)."""
    ts, vs = series
    j = bisect.bisect_right(ts, t) - 1
    return vs[j] if j >= 0 and t - ts[j] <= tol else None


def _split(pairs: list[tuple[float, int]]) -> tuple[list[float], list]:
    return [p[0] for p in pairs], [p[1] for p in pairs]


def other_houses(db: sqlite3.Connection, rows: list[dict], buckets: dict, buckets_n: int) -> dict:
    if not (has(db, "bz_xah") and has(db, "bz_items")):
        return {}
    names = dict(db.execute("SELECT house, name FROM bz_houses"))
    watch = {r["id"]: r for r in rows if r.get("w")}
    if not watch:
        return {}
    marks = ",".join("?" * len(watch))
    # house -> item -> [(t, median, floor, qty)]
    theirs: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
    for snap, house, item, qty, floor, med in db.execute(
            f"SELECT snapshot, house, item, quantity, floor, median FROM bz_xah WHERE item IN ({marks}) "
            "ORDER BY snapshot", tuple(watch)):
        theirs[item][house].append((epoch(snap), med, floor, qty))
    if not theirs:
        return {"houses": names}
    ours: dict[int, list] = defaultdict(list)
    for snap, item, med in db.execute(
            f"SELECT snapshot, item, median FROM bz_items WHERE item IN ({marks}) ORDER BY snapshot", tuple(watch)):
        ours[item].append((epoch(snap), med))

    hits = n = 0
    for item, by_house in theirs.items():
        r = watch[item]
        latest = {h: s[-1] for h, s in by_house.items() if s}
        newest = max(v[0] for v in latest.values())
        fresh = {h: v for h, v in latest.items() if newest - v[0] <= 3 * 3600}
        bk = buckets[item % buckets_n].get(item)
        if bk is not None:
            bk["x"] = sorted([[names.get(h, f"House {h}"), v[2], v[3], v[1], int(v[0])] for h, v in latest.items()],
                             key=lambda x: x[1] or 0)
        o_series = {h: _split([(t, med) for t, med, _, _ in s]) for h, s in by_house.items()}
        our_pts = ours.get(item, [])
        our = _split(our_pts)

        def moves(t: float, hours: float = 6) -> tuple[float | None, float | None]:
            o = []
            for s in o_series.values():
                a, b = _series_at(s, t - hours * 3600), _series_at(s, t)
                if a and b:
                    o.append(100.0 * (b / a - 1))
            a, b = _series_at(our, t - hours * 3600), _series_at(our, t)
            return (statistics.median(o) if len(o) >= 2 else None,
                    100.0 * (b / a - 1) if a and b else None)

        def is_lead(o6, m6) -> bool:
            return o6 is not None and m6 is not None and abs(o6) >= LEAD_MIN and abs(m6) < LEAD_LAG * abs(o6)

        # Track record: every past hour the signal fired, did ours move the same way within 24h?
        last_fire = -1e18
        end = our_pts[-1][0] if our_pts else 0
        for t, _ in our_pts:
            if t + 24 * 3600 > end or t - last_fire < 12 * 3600:
                continue
            o6, m6 = moves(t)
            if is_lead(o6, m6):
                now_p, later = _series_at(our, t), _series_at(our, t + 24 * 3600)
                if now_p and later:
                    n += 1
                    hits += (later > now_p) == (o6 > 0)
                    last_fire = t
        meds = [v[1] for v in fresh.values() if v[1]]
        our_now = our_pts[-1][1] if our_pts else None
        if meds and our_now:
            o6, m6 = moves(our_pts[-1][0])
            cheap_h = min(fresh, key=lambda h: fresh[h][2] or 1e18)
            r["xah"] = {"vs": round(our_now / statistics.median(meds), 3),
                        "o6": None if o6 is None else round(o6, 1), "m6": None if m6 is None else round(m6, 1),
                        "lead": round(o6, 1) if is_lead(o6, m6) else None, "nh": len(meds),
                        "cheap": names.get(cheap_h, f"House {cheap_h}"), "cheap_floor": fresh[cheap_h][2]}
    return {"houses": names, "hits": hits, "n": n, "lead_min": LEAD_MIN}


def auctionator(db: sqlite3.Connection, rows: list[dict], buckets: dict, buckets_n: int) -> dict:
    if not has(db, "addon_latest"):
        return {}
    realms = db.execute("SELECT realm, COUNT(*), MAX(day) FROM addon_latest GROUP BY realm").fetchall()
    if not realms:
        return {}
    realm = os.environ.get("ADDON_REALM") or max(
        realms, key=lambda x: ("horde" in x[0].lower(), x[2] or "", x[1]))[0]
    by_id = {r["id"]: r for r in rows}
    for item, price, day in db.execute("SELECT item, price, day FROM addon_latest WHERE realm = ?", (realm,)):
        if item in by_id and price:
            by_id[item]["ad"] = {"p": price, "day": day}
    daily: dict[int, list] = defaultdict(list)
    for item, day, lo, hi, av in db.execute(
            "SELECT item, day, low, high, avail FROM addon_daily WHERE realm = ? ORDER BY item, day", (realm,)):
        daily[item].append([int(epoch(day + "T12:00:00Z")), lo, hi, av])
    posts: dict[int, list] = defaultdict(list)
    for item, t, p, q in db.execute("SELECT item, time, price, quantity FROM addon_posts ORDER BY item, time"):
        posts[item].append([t, p, q])
    for item in set(daily) | set(posts):
        bk = buckets[item % buckets_n].get(item)
        if bk is not None:
            if item in daily:
                bk["ad"] = daily[item][-60:]
            if item in posts:
                bk["po"] = posts[item][-50:]
    at = db.execute("SELECT v FROM meta WHERE k = 'addon_import_at'").fetchone()
    # Newest posts across all items, for the dashboard's "My trades" tab.
    recent = sorted(([item, t, p, q] for item, lst in posts.items() for t, p, q in lst),
                    key=lambda x: x[1], reverse=True)[:100]
    return {"realm": realm, "realms": [r[0] for r in realms], "imported": at[0] if at else None,
            "items": sum(1 for r in rows if r.get("ad")), "posts": sum(len(v) for v in posts.values()),
            "recent": recent}


def enrich(db: sqlite3.Connection, rows: list[dict], buckets: dict, buckets_n: int) -> dict:
    out: dict = {"built": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for key, fn in (("mat", lambda: material_costs(rows)),
                    ("xah", lambda: other_houses(db, rows, buckets, buckets_n)),
                    ("addon", lambda: auctionator(db, rows, buckets, buckets_n))):
        try:
            out[key] = fn()
        except Exception as e:  # one broken extra must never block the dashboard
            print(f"WARNING extras {key} failed: {type(e).__name__}: {e}")
            out[key] = None
    return out
