"""Paper portfolio: starts with 400 gold on START and trades the daily watchlist flip picks.

It only ever spends what it has: 400g plus or minus what its trades made. Nothing is bought in
the game; it is a simulated ledger kept in the database, and past trades are never rewritten.

Rules, applied to each hourly snapshot in order (nothing trades in the QUIET hours of flips.py, and picks with a
window in them are left out):
  buy   in a pick's buy window, at or under its buy price, from the real listings (whole stacks),
        with at most CAP of the portfolio in one item, SHARE of its daily sales and
        LISTED_SHARE of what is listed
  sell  at the target or better at any time; once the sell window ends, at any price that at least
        breaks even; and HOLD_DAYS days after the window opened, at whatever the price is.
        Sales undercut the cheapest listing by UNDERCUT, pay the 5% auction house cut, and are
        limited to SELL_SHARE of an average hour's sales, so thin items take several hours.

CAP, HOLD_DAYS and the break-even rule come from replaying picks since 2026-12-15 (--replay).

Used by dashboard/build.py; run alone to replay the rules from a past date on a copy:
  python3 alerts/portfolio.py data/ah.sqlite --replay 2026-12-15
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flips  # noqa: E402
from flips import AH_CUT, ET, WIN  # noqa: E402

START = datetime(2026, 12, 29)   # ET midnight; buy windows from here on count
START_COPPER = 400 * 10000
CAP = 0.25            # most of the portfolio's value that goes into one item
HOLD_DAYS = 1         # this long after the sell window opened, sell at any price
SHARE = 0.10          # never buy more than this share of an item's average daily sales
LISTED_SHARE = 0.20   # nor of what is listed, so thin items (Darkmoon cards) stay small
SELL_SHARE = 0.25     # share of an average hour's sales we can expect to be ours
UNDERCUT = 0.01
MIN_GAP_S = 900       # the scan and the API refill can stamp one snapshot seconds apart

SCHEMA = """
CREATE TABLE IF NOT EXISTS pf_orders (           -- picks the portfolio follows, frozen when first seen
  day TEXT NOT NULL, item INTEGER NOT NULL, buy_start TEXT, sell_start TEXT,
  buy_at INTEGER, sell_at INTEGER, pred REAL, PRIMARY KEY (day, item)
);
CREATE TABLE IF NOT EXISTS pf_fills (            -- the ledger; copper is what left (buy) or reached (sell) the purse
  id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL, day TEXT NOT NULL, item INTEGER NOT NULL,
  side TEXT NOT NULL, qty INTEGER NOT NULL, copper INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pf_value (snapshot TEXT PRIMARY KEY, cash INTEGER, items INTEGER);
"""


def utc(snap: str) -> datetime:
    return datetime.fromisoformat(snap.replace("Z", "+00:00"))


def et(snap: str) -> datetime:
    """ET wall-clock hour of a snapshot, like flips.series."""
    return utc(snap).astimezone(ET).replace(tzinfo=None, minute=0, second=0, microsecond=0)


def cash(db: sqlite3.Connection) -> int:
    return START_COPPER + db.execute(
        "SELECT COALESCE(SUM(CASE side WHEN 'sell' THEN copper ELSE -copper END), 0) FROM pf_fills").fetchone()[0]


def positions(db: sqlite3.Connection) -> list[dict]:
    """Every order that bought something, open or closed."""
    out = []
    for r in db.execute(
            "SELECT o.day, o.item, o.buy_start, o.sell_start, o.buy_at, o.sell_at, o.pred, "
            "SUM(CASE f.side WHEN 'buy' THEN f.qty ELSE 0 END), SUM(CASE f.side WHEN 'buy' THEN f.copper ELSE 0 END), "
            "SUM(CASE f.side WHEN 'sell' THEN f.qty ELSE 0 END), SUM(CASE f.side WHEN 'sell' THEN f.copper ELSE 0 END), "
            "MAX(f.snapshot) FROM pf_orders o JOIN pf_fills f ON f.day = o.day AND f.item = o.item "
            "GROUP BY o.day, o.item ORDER BY MIN(f.id)"):
        p = dict(zip(("day", "item", "buy", "sell", "buy_at", "sell_at", "pred",
                      "bought", "cost", "sold", "got", "last"), r))
        p["left"] = p["bought"] - p["sold"]
        out.append(p)
    return out


def last_price(db: sqlite3.Connection, item: int, snap: str) -> int:
    r = db.execute("SELECT price FROM watch_hourly WHERE item = ? AND snapshot <= ? AND price > 0 "
                   "ORDER BY snapshot DESC LIMIT 1", (item, snap)).fetchone()
    return r[0] if r else 0


def sold_per_hour(db: sqlite3.Connection, item: int, snap: str) -> float | None:
    since = flips.iso(utc(snap) - timedelta(days=7))
    n, s = db.execute("SELECT COUNT(*), SUM(sold_qty) FROM bz_items WHERE item = ? AND snapshot > ? AND snapshot <= ? "
                      "AND sold_qty IS NOT NULL", (item, since, snap)).fetchone()
    return s / n if n >= 6 else None


def offers(db: sqlite3.Connection, item: int, snap: str, limit: int) -> tuple[list[tuple[float, int]], bool]:
    """(unit price, quantity) at or under limit, cheapest first; and whether these are real stacks.
    Listings are kept 3 days, so a replay falls back to how much sat within 5/10/20% of the floor."""
    rows = db.execute("SELECT unit, quantity FROM bz_listings WHERE item = ? AND snapshot = ? AND unit > 0 "
                      "ORDER BY unit, quantity", (item, snap)).fetchall()
    if rows:
        return [r for r in rows if r[0] <= limit], True
    r = db.execute("SELECT floor, qty_5, qty_10, qty_20 FROM bz_items WHERE item = ? AND snapshot = ?", (item, snap)).fetchone()
    if r and r[0]:
        f, a, b, c = r
        steps = [(f * 1.025, a), (f * 1.075, b - a), (f * 1.15, c - b)]
    else:
        p, q = db.execute("SELECT price, quantity FROM watch_hourly WHERE item = ? AND snapshot = ?", (item, snap)).fetchone()
        steps = [(p * 1.025, q // 10)]
    return [(u, n) for u, n in steps if u <= limit and n > 0], False


def step(db: sqlite3.Connection, snap: str) -> None:
    """Trade one snapshot: sales first, so their gold can be spent in the same hour."""
    t = et(snap)
    now, listed = {}, {}
    for i, p, q in db.execute(
            "SELECT item, price, quantity FROM watch_hourly WHERE snapshot = ? AND price > 0 AND quantity > 0", (snap,)):
        now[i], listed[i] = p, q

    def fill(p: dict, side: str, qty: int, copper: float) -> None:
        db.execute("INSERT INTO pf_fills (snapshot, day, item, side, qty, copper) VALUES (?,?,?,?,?,?)",
                   (snap, p["day"], p["item"], side, qty, round(copper)))

    for p in [] if flips.quiet(t.hour) else positions(db):
        opens = datetime.fromisoformat(p["sell"])
        if not p["left"] or p["item"] not in now:
            continue
        net = now[p["item"]] * (1 - UNDERCUT) * (1 - AH_CUT)
        window_over = t >= opens + timedelta(hours=WIN - 1)   # its last snapshot counts as the end
        if not (now[p["item"]] >= p["sell_at"] or t >= opens + timedelta(days=HOLD_DAYS)
                or (window_over and net >= p["cost"] / p["bought"])):
            continue
        rate = sold_per_hour(db, p["item"], snap)
        if rate is None:   # no sales estimate yet: go by how much is listed
            rate = listed[p["item"]] * SHARE
        qty = min(p["left"], max(1, int(rate * SELL_SHARE)))
        fill(p, "sell", qty, qty * net)

    held = [p for p in positions(db) if p["left"]]
    purse = cash(db)
    value = purse + sum(p["left"] * last_price(db, p["item"], snap) * (1 - AH_CUT) for p in held)
    orders = [] if flips.quiet(t.hour) else db.execute("SELECT day, item, buy_start, buy_at FROM pf_orders ORDER BY pred DESC").fetchall()
    for r in orders:
        o = dict(zip(("day", "item", "buy", "buy_at"), r))
        opens = datetime.fromisoformat(o["buy"])
        if not opens <= t < opens + timedelta(hours=WIN) or now.get(o["item"], o["buy_at"] + 1) > o["buy_at"]:
            continue
        mine = [p for p in held if p["item"] == o["item"]]
        room = min(purse, value * CAP - sum(p["left"] * p["cost"] / p["bought"] for p in mine))
        book, stacks = offers(db, o["item"], snap, o["buy_at"])
        rate = sold_per_hour(db, o["item"], snap)
        most = int(rate * 24 * SHARE if rate is not None else sum(n for _, n in book) * SHARE)
        most = max(1, min(most, int(listed[o["item"]] * LISTED_SHARE))) - sum(p["left"] for p in mine)
        qty, spent = 0, 0.0
        for unit, n in book:
            if not stacks:
                n = min(n, most - qty, int((room - spent) / unit))
            if n > 0 and qty + n <= most and spent + unit * n <= room:   # a stack is bought whole or not at all
                qty, spent = qty + n, spent + unit * n
        if qty:
            fill(o, "buy", qty, spent)
            purse -= round(spent)
            held = [p for p in positions(db) if p["left"]]

    items = sum(p["left"] * last_price(db, p["item"], snap) * (1 - AH_CUT) for p in held)
    db.execute("INSERT OR REPLACE INTO pf_value VALUES (?,?,?)", (snap, purse, round(items)))


def update(db: sqlite3.Connection, start: datetime = START) -> int:
    """Take in new picks and trade every snapshot not traded yet. Returns how many were new."""
    db.executescript(SCHEMA)
    with db:
        picks = db.execute("SELECT day, item, buy_start, sell_start, buy_at, sell_at, pred FROM flip_recs "
                           "WHERE buy_start >= ?", (start.isoformat(),)).fetchall()
        db.executemany("INSERT OR IGNORE INTO pf_orders VALUES (?,?,?,?,?,?,?)",
                       [r for r in picks if flips.awake(r[2], r[3])])
        # Orders taken in before the quiet-hours rule: drop the ones that never bought anything.
        db.executemany("DELETE FROM pf_orders WHERE day = ? AND item = ? AND NOT EXISTS "
                       "(SELECT 1 FROM pf_fills f WHERE f.day = pf_orders.day AND f.item = pf_orders.item)",
                       [r[:2] for r in db.execute("SELECT day, item, buy_start, sell_start FROM pf_orders").fetchall()
                        if not flips.awake(r[2], r[3])])
    done = db.execute("SELECT MAX(snapshot) FROM pf_value").fetchone()[0]
    begin = flips.iso(start.replace(tzinfo=ET))
    n = 0
    for (snap,) in db.execute("SELECT DISTINCT snapshot FROM watch_hourly WHERE snapshot >= ? AND snapshot > ? "
                              "ORDER BY snapshot", (begin, done or "")).fetchall():
        if done and (utc(snap) - utc(done)).total_seconds() < MIN_GAP_S:
            continue
        with db:   # one snapshot is traded completely or not at all
            step(db, snap)
        done, n = snap, n + 1
    return n


def preview(db: sqlite3.Connection, items: list[int], now: datetime) -> list[dict]:
    """Before the start: what the first day would buy if its picks were made from today's data."""
    day = START.date().isoformat()
    rows = [dict(zip(("day", "item", "buy", "sell", "buy_at", "sell_at", "pred"), r)) for r in db.execute(
        "SELECT day, item, buy_start, sell_start, buy_at, sell_at, pred FROM flip_recs WHERE buy_start >= ?", (START.isoformat(),))]
    for item, p in flips.plan_all(db, items, flips.report_time(START)).items():
        if p and p["ok"]:
            b, s = flips.trade_windows(START, p)
            rows.append({"day": day, "item": item, "buy": b.isoformat(), "sell": s.isoformat(),
                         "buy_at": p["buy_at"], "sell_at": p["sell_at"], "pred": p["pred"]})
    return [p for p in rows if flips.awake(p["buy"], p["sell"])]


def report(db: sqlite3.Connection, now: datetime | None = None) -> dict:
    """Everything the dashboard shows (data/portfolio.json)."""
    now = now or datetime.now(timezone.utc)
    now_et = now.astimezone(ET).replace(tzinfo=None)
    wl = {x["id"]: x["name"] for x in flips.watchlist()}
    snap = db.execute("SELECT MAX(snapshot) FROM watch_hourly").fetchone()[0]
    started = now_et >= START
    purse, pos = cash(db), positions(db)
    held = [p for p in pos if p["left"]]
    for p in held:
        p["price"] = last_price(db, p["item"], snap)
        p["value"] = round(p["left"] * p["price"] * (1 - AH_CUT))
        p["sell_by"] = (datetime.fromisoformat(p["sell"]) + timedelta(days=HOLD_DAYS)).isoformat()
        p["even"] = round(p["cost"] / p["bought"] / (1 - AH_CUT) / (1 - UNDERCUT))
    value = purse + sum(p["value"] for p in held)

    if started:
        bought = {(p["day"], p["item"]) for p in pos}
        cut = (now_et - timedelta(hours=WIN)).isoformat()
        plan = [dict(zip(("day", "item", "buy", "sell", "buy_at", "sell_at", "pred"), r)) for r in db.execute(
            "SELECT * FROM pf_orders WHERE buy_start > ?", (cut,)) if (r[0], r[1]) not in bought]
    else:
        plan = preview(db, list(wl), now)
    buys = []
    for p in sorted(plan, key=lambda p: (p["buy"], -p["pred"])):
        rate = sold_per_hour(db, p["item"], snap)
        have = [h for h in held if h["item"] == p["item"]]
        room = value * CAP - sum(h["left"] * h["cost"] / h["bought"] for h in have)
        p["qty"] = max(0, int(room / p["buy_at"]))
        if rate is not None:
            listed = db.execute("SELECT quantity FROM watch_hourly WHERE item = ? ORDER BY snapshot DESC LIMIT 1",
                                (p["item"],)).fetchone()
            most = min(rate * 24 * SHARE, (listed[0] if listed else 0) * LISTED_SHARE)
            p["qty"] = min(p["qty"], max(1, int(most)) - sum(h["left"] for h in have))
        if p["qty"] > 0:
            buys.append(p)

    closed = [p for p in pos if not p["left"]]
    for p in buys + pos:
        p["n"] = wl.get(p["item"])
    return {"start": START.date().isoformat(), "started": started, "start_copper": START_COPPER, "cap": CAP,
            "hold_days": HOLD_DAYS, "quiet": flips.QUIET, "win": WIN, "cash": purse, "value": value, "holdings": held, "buys": buys,
            "closed": closed[::-1], "won": sum(p["got"] > p["cost"] for p in closed),
            "values": [[int(utc(s).timestamp()), c + i] for s, c, i in db.execute("SELECT * FROM pf_value ORDER BY snapshot")]}


def main() -> int:
    if len(sys.argv) < 4 or sys.argv[2] != "--replay":
        print(__doc__)
        return 2
    db = sqlite3.connect(":memory:")
    sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).backup(db)
    db.executescript("DROP TABLE IF EXISTS pf_orders; DROP TABLE IF EXISTS pf_fills; DROP TABLE IF EXISTS pf_value;")
    update(db, datetime.fromisoformat(sys.argv[3]))
    names = {x["id"]: x["name"] for x in flips.watchlist()}
    for p in positions(db):
        print(f"{p['buy'][5:13]} {names.get(p['item'], p['item'])[:30]:30} {p['bought']:6} for {p['cost'] / 1e4:7.1f}g  "
              + (f"sold {p['got'] / 1e4:7.1f}g {p['got'] / p['cost'] - 1:+.0%}" if not p["left"] else f"{p['left']} left"))
    r = report(db)
    print(f"value {r['value'] / 1e4:.0f}g, cash {r['cash'] / 1e4:.0f}g, {r['won']} of {len(r['closed'])} closed trades made money")
    return 0


if __name__ == "__main__":
    sys.exit(main())
