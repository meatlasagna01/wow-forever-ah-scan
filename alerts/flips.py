"""Intraday flip plan for the watchlist: when in the day (ET) each item is usually cheapest
and when it is usually priciest, from the hourly history kept forever in watch_hourly.

For every item it tries every 2-hour buy window and every 2-hour sell window 2 to 12 hours
later (crossing midnight is fine), and replays each of the last LOOKBACK_DAYS days: what the
item cost in the buy window that day versus what it sold for in the sell window. A window pair
is only suggested when, after the 5% auction house cut, it made money on most days.

Used by alerts.py for the daily Discord report; run alone to print the plan:
  python3 alerts/flips.py [path/to/ah.sqlite]
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
LOOKBACK_DAYS = int(os.environ.get("FLIP_LOOKBACK_DAYS", "14"))
AH_CUT = 0.05             # the auction house keeps 5% of the sale
MIN_DAYS = 6              # replayable days needed before an item gets a plan
MIN_NET = float(os.environ.get("FLIP_MIN_NET", "0.03"))   # typical profit after the cut
MIN_HIT = float(os.environ.get("FLIP_MIN_HIT", "0.6"))    # share of days it made money
WIN = 2                   # window length, hours
WEEKDAY_WEEKS = int(os.environ.get("FLIP_WEEKDAY_WEEKS", "8"))  # past same weekdays used for today's plan


def hour_label(h: int) -> str:
    h %= 24
    return {0: "midnight", 12: "noon"}.get(h, f"{h % 12} {'AM' if h < 12 else 'PM'}")


def window_label(h: int) -> str:
    a, b = h % 24, (h + WIN) % 24
    if a in (0, 12) or b in (0, 12):
        return f"{hour_label(a)} to {hour_label(b)}"
    sa, sb = hour_label(a).split(), hour_label(b).split()
    return f"{sa[0]}-{sb[0]} {sb[1]}" if sa[1] == sb[1] else f"{hour_label(a)}-{hour_label(b)}"


def series(db: sqlite3.Connection, item: int, since: datetime) -> dict[datetime, int]:
    """Hourly price keyed by the ET hour (naive local datetime, minutes dropped)."""
    out: dict[datetime, int] = {}
    for snap, price in db.execute(
            "SELECT snapshot, price FROM watch_hourly WHERE item = ? AND snapshot >= ? AND price > 0",
            (item, since.isoformat().replace("+00:00", "Z"))):
        t = datetime.fromisoformat(snap.replace("Z", "+00:00")).astimezone(ET).replace(tzinfo=None)
        out[t.replace(minute=0, second=0, microsecond=0)] = price
    return out


def window_price(s: dict[datetime, int], start: datetime) -> float | None:
    v = [s[k] for k in (start + timedelta(hours=i) for i in range(WIN)) if k in s]
    return sum(v) / len(v) if v else None


def plan_item(db: sqlite3.Connection, item: int, now: datetime | None = None) -> dict | None:
    now = now or datetime.now(timezone.utc)
    s = series(db, item, now - timedelta(days=max(LOOKBACK_DAYS, 7 * WEEKDAY_WEEKS) + 1))
    if len(s) < MIN_DAYS * 18:
        return None
    today = now.astimezone(ET).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    days = [today - timedelta(days=i) for i in range(1, LOOKBACK_DAYS + 1)]
    # Same weekday as today (e.g. the last Sundays), so the plan fits the day it is sent on:
    # raid nights and weekends move prices differently.
    wdays = [today - timedelta(days=7 * i) for i in range(1, WEEKDAY_WEEKS + 1)]

    def replay(ds: list[datetime], b: int, gap: int) -> list[float]:
        out = []
        for d in ds:
            bp = window_price(s, d + timedelta(hours=b))
            sp = window_price(s, d + timedelta(hours=b + gap))
            if bp and sp:
                out.append(sp * (1 - AH_CUT) / bp - 1)
        return out

    best = None
    for b in range(24):
        for gap in range(WIN, 13):
            ratios = replay(days, b, gap)
            if len(ratios) < MIN_DAYS:
                continue
            net = median(ratios)
            hit = sum(r > 0 for r in ratios) / len(ratios)
            score = net * hit
            wr = replay(wdays, b, gap)
            wnet = median(wr) if len(wr) >= 2 else None
            if wnet is not None:
                # Half the weight on how this window pair did on today's weekday.
                score = 0.5 * score + 0.5 * wnet * (sum(r > 0 for r in wr) / len(wr))
            if best is None or score > best["score"]:
                r7 = ratios[:7]   # days are newest first
                best = {"net7": median(r7), "hit7": sum(r > 0 for r in r7) / len(r7),
                        "item": item, "buy_h": b, "sell_h": (b + gap) % 24, "gap": gap, "net": net, "hit": hit,
                        "days": len(ratios), "score": score, "wnet": wnet, "wdays": len(wr),
                        "wwon": sum(r > 0 for r in wr)}
    if not best:
        return None
    # Price targets: today's level (median of the last 24 hours) times how far the buy and sell
    # window usually sits from its day's median, so a market-wide slide or spike shows up at once.
    last = max(s)
    level = median(v for k, v in s.items() if k > last - timedelta(hours=24))
    rel_b = []
    for d in days:
        day = [v for k, v in s.items() if d <= k < d + timedelta(hours=24)]
        if len(day) < 12:
            continue
        m = median(day)
        bp = window_price(s, d + timedelta(hours=best["buy_h"]))
        if bp:
            rel_b.append(bp / m)
    best["buy_at"] = round(level * median(rel_b)) if rel_b else round(level)
    # Sell target is the typical day's gain on top of the buy price, so it matches the profit shown.
    best["sell_at"] = round(best["buy_at"] * (1 + best["net"]) / (1 - AH_CUT))
    # The window pair is picked from all days, so also ask that it still worked over the last week.
    best["ok"] = (best["net"] >= MIN_NET and best["hit"] >= MIN_HIT and best["net7"] > 0
                  and (best["wnet"] is None or best["wnet"] > 0))
    return best


def moves(db: sqlite3.Connection, item: int, now: datetime | None = None) -> dict:
    """Latest price plus its change over 24 hours and 7 days (nearest hourly point)."""
    now = now or datetime.now(timezone.utc)
    row = db.execute("SELECT snapshot, price, quantity FROM watch_hourly WHERE item = ? AND price > 0 "
                     "ORDER BY snapshot DESC LIMIT 1", (item,)).fetchone()
    if not row:
        return {}
    t0 = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
    out = {"price": row[1], "qty": row[2]}
    for key, hours in (("d1", 24), ("d7", 168)):
        cut = (t0 - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
        old = db.execute("SELECT price FROM watch_hourly WHERE item = ? AND price > 0 AND snapshot <= ? "
                         "ORDER BY snapshot DESC LIMIT 1", (item, cut)).fetchone()
        out[key] = (row[1] / old[0] - 1) if old else None
    return out


def watchlist() -> list[dict]:
    return json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]


def main() -> int:
    db = sqlite3.connect(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AH_DB", "data/ah.sqlite"))
    for x in watchlist():
        p = plan_item(db, x["id"])
        if not p:
            print(f"{x['group']:8} {x['name'][:30]:30} not enough history")
            continue
        print(f"{x['group']:8} {x['name'][:30]:30} {'OK ' if p['ok'] else '-- '} buy {window_label(p['buy_h']):>14} "
              f"sell {window_label(p['sell_h']):>14}  net {p['net'] * 100:+5.1f}% (7d {p['net7'] * 100:+5.1f}%)  won {p['hit'] * 100:3.0f}% of "
              f"{p['days']} days  same weekday {'-' if p['wnet'] is None else f'{p['wnet'] * 100:+.1f}% ({p['wwon']}/{p['wdays']})'}  buy~{p['buy_at']} sell~{p['sell_at']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
