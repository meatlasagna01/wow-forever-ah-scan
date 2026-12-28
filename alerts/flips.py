"""Intraday flip plan for the watchlist: when in the day (ET) each item is usually cheapest
and when it is usually priciest, from the hourly history kept forever in watch_hourly.

For every item it tries every 2-hour buy window and every 2-hour sell window 2 to 12 hours
later (crossing midnight is fine), and replays each of the last LOOKBACK_DAYS days: what the
item cost in the buy window that day versus what it sold for in the sell window. A window pair
is only suggested when, after the 5% auction house cut, it made money on most days. Windows that
touch the QUIET hours are never tried, and saved picks from before that rule are left out.

Track record: every plan the daily report sends is saved in flip_recs and graded once its
sell window has passed (what the buy and sell windows really cost that day). The grades feed
back into later plans: expected profits are scaled by how the picks really did, and an item
whose picks keep losing money is benched until its history improves. The first run replays
the past BACKFILL_DAYS days so there is a track record from day one.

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
QUIET = (1, 9)            # no buying or selling from 1 AM to 9 AM ET (C's rule, 2026-12-28)
WEEKDAY_WEEKS = int(os.environ.get("FLIP_WEEKDAY_WEEKS", "8"))  # past same weekdays used for today's plan
REPORT_HOUR = int(os.environ.get("SUMMARY_HOUR", "9"))   # ET hour the daily plan goes out
BACKFILL_DAYS = int(os.environ.get("FLIP_BACKFILL_DAYS", "7"))
TRACK_DAYS = 30           # graded picks used for calibration and benching
BENCH_MIN = 3             # graded picks an item needs before it can be benched

SCHEMA = """
CREATE TABLE IF NOT EXISTS flip_recs (
  day TEXT NOT NULL, item INTEGER NOT NULL,      -- ET date the plan was sent
  buy_start TEXT, sell_start TEXT,               -- ET local hour the windows open (ISO, naive)
  buy_at INTEGER, sell_at INTEGER, pred REAL,    -- targets and expected profit after the cut
  real_buy REAL, real_sell REAL, actual REAL,    -- filled in when graded
  filled INTEGER,                                -- 1 if the buy window was at or under buy_at
  graded INTEGER DEFAULT 0, backfill INTEGER DEFAULT 0,
  PRIMARY KEY (day, item)
);
"""


def hour_label(h: int) -> str:
    h %= 24
    return {0: "midnight", 12: "noon"}.get(h, f"{h % 12} {'AM' if h < 12 else 'PM'}")


def window_label(h: int) -> str:
    a, b = h % 24, (h + WIN) % 24
    if a in (0, 12) or b in (0, 12):
        return f"{hour_label(a)} to {hour_label(b)}"
    sa, sb = hour_label(a).split(), hour_label(b).split()
    return f"{sa[0]}-{sb[0]} {sb[1]}" if sa[1] == sb[1] else f"{hour_label(a)}-{hour_label(b)}"


def quiet(hour: int) -> bool:
    return QUIET[0] <= hour % 24 < QUIET[1]


def window_ok(h: int) -> bool:
    """A window opening at hour h stays clear of the quiet hours."""
    return not any(quiet(h + i) for i in range(WIN))


def awake(buy_start: str, sell_start: str) -> bool:
    return all(window_ok(datetime.fromisoformat(s).hour) for s in (buy_start, sell_start))


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def series(db: sqlite3.Connection, item: int, since: datetime, until: datetime | None = None) -> dict[datetime, int]:
    """Hourly price keyed by the ET hour (naive local datetime, minutes dropped)."""
    out: dict[datetime, int] = {}
    for snap, price in db.execute(
            "SELECT snapshot, price FROM watch_hourly WHERE item = ? AND snapshot >= ? AND snapshot <= ? AND price > 0",
            (item, iso(since), iso(until) if until else "9999")):
        t = datetime.fromisoformat(snap.replace("Z", "+00:00")).astimezone(ET).replace(tzinfo=None)
        out[t.replace(minute=0, second=0, microsecond=0)] = price
    return out


def window_price(s: dict[datetime, int], start: datetime) -> float | None:
    v = [s[k] for k in (start + timedelta(hours=i) for i in range(WIN)) if k in s]
    return sum(v) / len(v) if v else None


def plan_item(db: sqlite3.Connection, item: int, now: datetime | None = None) -> dict | None:
    now = now or datetime.now(timezone.utc)
    s = series(db, item, now - timedelta(days=max(LOOKBACK_DAYS, 7 * WEEKDAY_WEEKS) + 1), now)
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
            if not (window_ok(b) and window_ok(b + gap)):
                continue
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


# ---------------------------------------------------------------- track record

def setup(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def report_time(day: datetime) -> datetime:
    """When the plan for an ET date goes out (aware UTC)."""
    return datetime(day.year, day.month, day.day, REPORT_HOUR, 30, tzinfo=ET).astimezone(timezone.utc)


def trade_windows(day: datetime, p: dict) -> tuple[datetime, datetime]:
    """ET-local start of the buy and sell windows for a plan sent on `day`. A buy window that
    has already passed when the report goes out (e.g. 1-3 AM) means tonight, not this morning."""
    d0 = datetime(day.year, day.month, day.day)
    buy = d0 + timedelta(hours=p["buy_h"])
    if p["buy_h"] < REPORT_HOUR:
        buy += timedelta(days=1)
    return buy, buy + timedelta(hours=p["gap"])


def save(db: sqlite3.Connection, day: datetime, plans: dict[int, dict | None], backfill: bool = False) -> None:
    rows = []
    for item, p in plans.items():
        if p and p["ok"]:
            b, sl = trade_windows(day, p)
            rows.append((day.date().isoformat(), item, b.isoformat(), sl.isoformat(), p["buy_at"], p["sell_at"],
                         p.get("pred", p["net"]), int(backfill)))
    with db:
        db.execute("DELETE FROM flip_recs WHERE day = ? AND graded = 0", (day.date().isoformat(),))
        db.executemany("INSERT OR IGNORE INTO flip_recs (day, item, buy_start, sell_start, buy_at, sell_at, pred, backfill) "
                       "VALUES (?,?,?,?,?,?,?,?)", rows)


def grade(db: sqlite3.Connection) -> int:
    """Grade picks whose sell window is over: average price in each window that day."""
    last = db.execute("SELECT MAX(snapshot) FROM watch_hourly").fetchone()[0]
    if not last:
        return 0
    last_et = datetime.fromisoformat(last.replace("Z", "+00:00")).astimezone(ET).replace(tzinfo=None)
    n = 0
    for day, item, bs, ss in db.execute(
            "SELECT day, item, buy_start, sell_start FROM flip_recs WHERE graded = 0").fetchall():
        b, sl = datetime.fromisoformat(bs), datetime.fromisoformat(ss)
        if sl + timedelta(hours=WIN - 1) > last_et:
            continue   # sell window not over yet
        s = series(db, item, b.replace(tzinfo=ET) - timedelta(hours=1), sl.replace(tzinfo=ET) + timedelta(hours=WIN))
        bp, sp = window_price(s, b), window_price(s, sl)
        actual = sp * (1 - AH_CUT) / bp - 1 if bp and sp else None
        buy_at = db.execute("SELECT buy_at FROM flip_recs WHERE day = ? AND item = ?", (day, item)).fetchone()[0]
        filled = int(bp is not None and bp <= buy_at)
        with db:
            db.execute("UPDATE flip_recs SET real_buy = ?, real_sell = ?, actual = ?, filled = ?, graded = ? "
                       "WHERE day = ? AND item = ?", (bp, sp, actual, filled, 1 if actual is not None else 2, day, item))
        n += 1
    return n


def track(db: sqlite3.Connection, today: datetime) -> dict:
    """Graded picks from the last TRACK_DAYS days: overall calibration and per-item record.
    Only picks whose buy window came in at or under the target count: the plan says to buy at
    the target or lower, so on other days there was no trade (counted as `skipped`)."""
    since = (today - timedelta(days=TRACK_DAYS)).date().isoformat()
    args = (since, today.date().isoformat())
    graded = [r for r in db.execute(
        "SELECT item, pred, actual, filled, buy_start, sell_start FROM flip_recs WHERE graded = 1 AND day >= ? AND day < ? "
        "ORDER BY day DESC", args) if awake(r[4], r[5])]
    rows = [r[:3] for r in graded if r[3]]
    skipped = len(graded) - len(rows)
    per: dict[int, list[tuple[float, float]]] = {}
    for item, pred, actual in rows:
        per.setdefault(item, []).append((pred, actual))
    calib = 1.0
    if len(rows) >= 10:
        mp = median(p for _, p, _ in rows)
        ma = median(a for _, _, a in rows)
        # How much of the expected profit really showed up, kept between 0.25 and 1.25.
        calib = min(1.25, max(0.25, ma / mp)) if mp > 0 else 1.0
    return {"calib": calib, "n": len(rows), "skipped": skipped, "won": sum(a > 0 for _, _, a in rows),
            "avg": (sum(a for _, _, a in rows) / len(rows)) if rows else None, "per": per}


def firm_up(plans: dict[int, dict | None], tr: dict) -> None:
    """Apply the track record: scale expected profit, rank proven items higher, bench losers."""
    for item, p in plans.items():
        if not p:
            continue
        rec = tr["per"].get(item, [])
        p["pred"] = p["net"] * tr["calib"]
        p["rec_n"], p["rec_won"] = len(rec), sum(a > 0 for _, a in rec)
        p["rec_avg"] = median(a for _, a in rec) if rec else None
        p["benched"] = False
        if len(rec) >= BENCH_MIN:
            rate = p["rec_won"] / len(rec)
            p["score"] *= 0.5 + rate          # 100% record = 1.5x, 0% = 0.5x
            if p["ok"] and (rate < 0.5 or p["rec_avg"] <= 0):
                p["ok"], p["benched"] = False, True
        if p["ok"] and p["pred"] < MIN_NET / 2:
            p["ok"] = False   # once scaled by the track record, too thin to bother


def plan_all(db: sqlite3.Connection, items: list[int], now: datetime) -> dict[int, dict | None]:
    today = now.astimezone(ET).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    plans = {}
    for i in items:
        try:
            plans[i] = plan_item(db, i, now)
        except Exception as e:  # one bad item must never block the rest
            print(f"WARNING flip plan for {i} failed: {type(e).__name__}: {e}", file=sys.stderr)
            plans[i] = None
    firm_up(plans, track(db, today))
    return plans


def day_results(db: sqlite3.Connection, day: datetime) -> list[tuple]:
    """Picks sent on an ET date: item, windows, targets, expected, what happened."""
    return [r for r in db.execute(
        "SELECT item, buy_start, sell_start, buy_at, sell_at, pred, real_buy, real_sell, actual, filled, "
        "graded FROM flip_recs WHERE day = ? ORDER BY pred DESC", (day.date().isoformat(),)) if awake(r[1], r[2])]


def backfill(db: sqlite3.Connection, items: list[int], now: datetime) -> int:
    """Replay the plans of past days that have none saved, as if sent at the report hour."""
    today = now.astimezone(ET).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    have = {r[0] for r in db.execute("SELECT DISTINCT day FROM flip_recs")}
    n = 0
    for k in range(BACKFILL_DAYS, 0, -1):
        day = today - timedelta(days=k)
        if day.date().isoformat() in have:
            continue
        save(db, day, plan_all(db, items, report_time(day)), backfill=True)
        grade(db)
        n += 1
    return n


def watchlist() -> list[dict]:
    return json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]


def main() -> int:
    db = sqlite3.connect(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AH_DB", "data/ah.sqlite"))
    setup(db)
    now = datetime.now(timezone.utc)
    print(f"backfilled {backfill(db, [x['id'] for x in watchlist()], now)} days, graded {grade(db)}")
    tr = track(db, now.astimezone(ET).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0))
    print(f"track record: {tr['won']} of {tr['n']} picks made money, avg {(tr['avg'] or 0) * 100:+.1f}%, "
          f"expected profits scaled x{tr['calib']:.2f}")
    plans = plan_all(db, [x["id"] for x in watchlist()], now)
    for x in watchlist():
        p = plans[x["id"]]
        if not p:
            print(f"{x['group']:8} {x['name'][:30]:30} not enough history")
            continue
        print(f"{x['group']:8} {x['name'][:30]:30} {'OK ' if p['ok'] else ('BEN' if p['benched'] else '-- ')} buy {window_label(p['buy_h']):>14} "
              f"sell {window_label(p['sell_h']):>14}  net {p['net'] * 100:+5.1f}% (7d {p['net7'] * 100:+5.1f}%)  won {p['hit'] * 100:3.0f}% of "
              f"{p['days']} days  same weekday {'-' if p['wnet'] is None else f'{p['wnet'] * 100:+.1f}% ({p['wwon']}/{p['wdays']})'}  buy~{p['buy_at']} sell~{p['sell_at']}  record {p['rec_won']}/{p['rec_n']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
