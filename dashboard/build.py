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


def build_social(db: sqlite3.Connection, out: str, watch_names: dict, watch: dict) -> int:
    """Write data/social.json: hourly mention counts per item/tag, chatter spikes and recent posts."""
    if not db.execute("SELECT name FROM sqlite_master WHERE name = 'social_posts'").fetchone():
        return 0
    now = int(datetime.now(timezone.utc).timestamp())
    cut30, cut7, cut1 = now - 30 * 86400, now - 7 * 86400, now - 86400
    series: dict[str, dict[int, list[int]]] = defaultdict(dict)  # key -> hour -> [mentions, up, down]
    stats: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0])   # key -> [24h, prior 6d, up 24h, down 24h]
    recent = []
    rows = db.execute(
        "SELECT id, src, kind, created, score, comments, title, body, link, fv, items, tags, tones, dir "
        "FROM social_posts WHERE created >= ? ORDER BY created DESC", (cut30,)
    ).fetchall()
    for (pid, src, kind, created, score, ncom, title, body, link, fv, items, tags, tones, d) in rows:
        items, tags, tones = json.loads(items), json.loads(tags), json.loads(tones)
        keys = [str(i) for i in items] + tags
        hour = created // 3600 * 3600
        for k in keys:
            cell = series[k].setdefault(hour, [0, 0, 0])
            cell[0] += 1
            cell[1] += d > 0
            cell[2] += d < 0
            st = stats[k]
            if created >= cut1:
                st[0] += 1
                st[2] += d > 0
                st[3] += d < 0
            elif created >= cut7:
                st[1] += 1
        if created >= now - 72 * 3600 and len(recent) < 200:
            recent.append({"t": created, "s": src, "k": kind, "sc": score, "nc": ncom, "ti": title,
                           "b": body[:280], "u": link, "fv": fv, "i": items, "g": tags, "to": tones, "d": d})
    volume = [list(r) for r in db.execute(
        "SELECT hour, SUM(CASE WHEN kind = 'p' THEN n ELSE 0 END), SUM(CASE WHEN kind = 'c' THEN n ELSE 0 END), "
        "SUM(tagged) FROM social_volume WHERE hour >= ? GROUP BY hour ORDER BY hour", (cut30,)
    )]
    first = db.execute("SELECT MIN(hour) FROM social_volume").fetchone()[0]
    # Spike = mentions in the last 24h vs the daily average of the 6 days before.
    prior_days = max(min(6, (cut1 - (first or cut1)) / 86400), 0)
    spikes = []
    for k, (d1, prior, up, down) in stats.items():
        base = prior / prior_days if prior_days >= 1 else None
        spikes.append({"k": k, "n": d1, "base": round(base, 2) if base is not None else None,
                       "x": round(d1 / max(base, 0.5), 2) if base is not None else None, "up": up, "down": down})
    spikes.sort(key=lambda s: (s["n"] == 0, -(s["x"] or 0), -s["n"]))
    labels = {str(i): n for i, n in watch_names.items()}
    with open(os.path.join(out, "data", "social.json"), "w", encoding="utf-8") as f:
        json.dump({
            "built": now, "first": first, "labels": labels, "watch": {str(i): g for i, g in watch.items()},
            "series": {k: sorted([h, *v] for h, v in hrs.items()) for k, hrs in series.items()},
            "spikes": spikes, "recent": recent, "volume": volume,
        }, f, separators=(",", ":"), ensure_ascii=False)
    return len(rows)


def build_twitch(db: sqlite3.Connection, out: str, watch_names: dict) -> int:
    """Write data/twitch.json: Forever stream viewers per signal over time, live and recent signal streams,
    and what watchlist prices did in the 24h after a big stream started farming or naming an item."""
    if not db.execute("SELECT name FROM sqlite_master WHERE name = 'twitch_polls'").fetchone():
        return 0
    now = int(datetime.now(timezone.utc).timestamp())
    polls = db.execute("SELECT t, streams, viewers, keys FROM twitch_polls WHERE t >= ? ORDER BY t",
                       (now - 14 * 86400,)).fetchall()
    if not polls:
        return 0
    sig = ("farming", "gold", "crafting", "raid")
    series = [[t, n, v] + [json.loads(k).get(x, [0, 0])[0] for x in sig] for t, n, v, k in polls]
    last_t, last_keys = polls[-1][0], json.loads(polls[-1][3])
    items_now = sorted(([k, *v] for k, v in last_keys.items() if k.isdigit()), key=lambda r: -r[1])
    # Usual farming viewers for this time of day (median of polls within 1.5 h of the clock time, last 7 days).
    same = [r[3] for r in series[:-1] if r[0] >= now - 7 * 86400
            and abs(((r[0] - last_t) / 3600 + 12) % 24 - 12) <= 1.5]
    usual = statistics.median(same) if len(same) >= 6 else None

    def price_at(item: int, t: int, after: bool) -> int | None:
        iso = datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        q = ("SELECT price FROM watch_hourly WHERE item = ? AND snapshot >= ? ORDER BY snapshot LIMIT 1" if after
             else "SELECT price FROM watch_hourly WHERE item = ? AND snapshot <= ? ORDER BY snapshot DESC LIMIT 1")
        row = db.execute(q, (item, iso)).fetchone()
        return row[0] if row else None

    has_watch = bool(db.execute("SELECT name FROM sqlite_master WHERE name = 'watch_hourly'").fetchone())
    sessions = []
    for (sid, login, name, lang, started, first_seen, last_seen, viewers, peak, title, sigs, items, first_sig,
         alerted) in db.execute(
            "SELECT id, login, name, lang, started, first_seen, last_seen, viewers, peak, title, signals, items, "
            "first_signal, alerted FROM twitch_sessions WHERE last_seen >= ? ORDER BY peak DESC LIMIT 300",
            (now - 14 * 86400,)):
        items = json.loads(items)
        moves = []
        if has_watch:
            for i in items[:6]:
                p0 = price_at(i, first_sig, False)
                p1 = price_at(i, first_sig + 24 * 3600, True) if first_sig + 24 * 3600 <= now else None
                pn = price_at(i, now, False)
                moves.append([i, p0, p1, pn])
        sessions.append({"id": sid, "l": login, "n": name, "lang": lang, "st": started, "f": first_sig,
                         "ls": last_seen, "live": last_seen == last_t, "v": viewers, "pk": peak, "ti": title,
                         "s": json.loads(sigs), "i": items, "m": moves, "a": alerted})
    sessions.sort(key=lambda x: (not x["live"], -x["ls"] // 3600, -x["pk"]))
    with open(os.path.join(out, "data", "twitch.json"), "w", encoding="utf-8") as f:
        json.dump({"built": now, "last": last_t, "first": polls[0][0], "signals": sig, "series": series,
                   "usual_farm": usual, "items_now": items_now,
                   "labels": {str(i): n for i, n in watch_names.items()}, "sessions": sessions},
                  f, separators=(",", ":"), ensure_ascii=False)
    return len(polls)


def build_news(db: sqlite3.Connection, out: str) -> int:
    """Write data/news.json: Wowhead WoW Forever articles and blue posts from the last 60 days."""
    if not db.execute("SELECT name FROM sqlite_master WHERE name = 'news_posts'").fetchone():
        return 0
    cfg = json.load(open(os.path.join(HERE, "..", "news.json"), encoding="utf-8"))
    now = int(datetime.now(timezone.utc).timestamp())
    rows = db.execute(
        "SELECT src, created, title, link, summary, blue, econ, words, items, tones, dir FROM news_posts "
        "WHERE created >= ? ORDER BY created DESC LIMIT 400", (now - 60 * 86400,)
    ).fetchall()
    posts = [{"s": src, "t": t, "ti": ti, "u": u, "b": b[:300], "bl": bl, "e": e, "w": json.loads(w),
              "i": json.loads(i), "to": json.loads(to), "d": d}
             for (src, t, ti, u, b, bl, e, w, i, to, d) in rows]
    with open(os.path.join(out, "data", "news.json"), "w", encoding="utf-8") as f:
        json.dump({"built": now, "econ_min": cfg["economy_min"], "alert_min": cfg["alert_min"], "posts": posts},
                  f, separators=(",", ":"), ensure_ascii=False)
    return len(posts)


def build_impact(db: sqlite3.Connection, out: str) -> int:
    """Write data/impact.json: news price forecasts, what really happened, and the track record."""
    sys.path.insert(0, os.path.join(HERE, "..", "collector"))
    import impact  # noqa: E402

    data = impact.dashboard_json(impact.Ctx(db))
    with open(os.path.join(out, "data", "impact.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    return len(data["recent"])


def build_raids(db: sqlite3.Connection, out: str) -> int:
    """Write data/raids.json: Warcraft Logs raid activity and how consumable prices move around it."""
    sys.path.insert(0, os.path.join(HERE, "..", "collector"))
    import raids  # noqa: E402

    data = raids.analyze(db)
    if not data:
        return 0
    with open(os.path.join(out, "data", "raids.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    return len(data["daily"])


def build_flips(db: sqlite3.Connection, out: str) -> int:
    """Write data/flips.json: the daily watchlist flip picks (alerts/flips.py) for the day calendar.

    Today's picks are the saved ones, the same as in the Discord report. From the report hour on
    the plan is saved here if it isn't yet, so prices stay put for the rest of the day; before
    that it is a preview that is recalculated on every build. Times are naive Eastern time."""
    sys.path.insert(0, os.path.join(HERE, "..", "alerts"))
    import flips  # noqa: E402

    wl = {x["id"]: x for x in flips.watchlist()}
    now = datetime.now(timezone.utc)
    now_et = now.astimezone(flips.ET).replace(tzinfo=None)
    today = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
    flips.setup(db)
    flips.grade(db)
    preview = False
    planned = []
    if not flips.day_results(db, today):
        plans = flips.plan_all(db, list(wl), now)
        if now_et.hour >= flips.REPORT_HOUR:
            flips.save(db, today, plans)
        else:
            preview = True
            for item, p in plans.items():
                if p and p["ok"]:
                    b, s = flips.trade_windows(today, p)
                    planned.append((today.date().isoformat(), item, b.isoformat(), s.isoformat(),
                                    p["buy_at"], p["sell_at"], p["pred"], None, None, None, 0))
    since = (today - timedelta(days=7)).date().isoformat()
    rows = db.execute("SELECT day, item, buy_start, sell_start, buy_at, sell_at, pred, real_buy, real_sell, actual, graded "
                      "FROM flip_recs WHERE day >= ? ORDER BY day, pred DESC", (since,)).fetchall() + planned
    rows = [r for r in rows if flips.awake(r[2], r[3])]   # picks from before the quiet-hours rule
    last = db.execute("SELECT MAX(snapshot) FROM watch_hourly").fetchone()[0]
    last_et = datetime.fromisoformat(last.replace("Z", "+00:00")).astimezone(flips.ET).replace(tzinfo=None) if last else today
    picks = []
    for day, item, bs, ss, buy_at, sell_at, pred, real_buy, real_sell, actual, graded in rows:
        b = datetime.fromisoformat(bs)
        # The buy window is over but the sell window isn't: show already whether the target was reached.
        if real_buy is None and b + timedelta(hours=flips.WIN - 1) <= last_et:
            start = b.replace(tzinfo=flips.ET)
            real_buy = flips.window_price(flips.series(db, item, start, start + timedelta(hours=flips.WIN)), b)
        x = wl.get(item, {})
        picks.append({"day": day, "id": item, "n": x.get("name"), "g": x.get("group"), "buy": bs, "sell": ss,
                      "buy_at": buy_at, "sell_at": sell_at, "pred": round(pred, 4),
                      "real_buy": round(real_buy) if real_buy else None,
                      "real_sell": round(real_sell) if real_sell else None,
                      "actual": round(actual, 4) if actual is not None else None,
                      "reached": real_buy <= buy_at if real_buy else None})
    tr = flips.track(db, today)
    with open(os.path.join(out, "data", "flips.json"), "w", encoding="utf-8") as f:
        json.dump({"win": flips.WIN, "report_hour": flips.REPORT_HOUR, "preview": today.date().isoformat() if preview else None,
                   "track": {"n": tr["n"], "won": tr["won"], "avg": tr["avg"], "days": flips.TRACK_DAYS}, "picks": picks},
                  f, separators=(",", ":"), ensure_ascii=False)
    return sum(p["day"] == today.date().isoformat() for p in picks)


def main() -> int:
    db_path = sys.argv[1] if len(sys.argv) > 1 else "data/ah.sqlite"
    out = sys.argv[2] if len(sys.argv) > 2 else "site"
    names = json.load(open(os.path.join(HERE, "names.json"), encoding="utf-8"))
    extra_path = os.path.join(os.path.dirname(db_path) or ".", "names_extra.json")
    if os.path.exists(extra_path):  # Forever items looked up from Blizzard by item_names.py
        names.update({k: v for k, v in json.load(open(extra_path, encoding="utf-8")).items() if v})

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

    # Watchlist items: use their permanent, gap-filled history (includes quantity-0 hours).
    try:
        wl = json.load(open(os.path.join(HERE, "..", "watchlist.json"), encoding="utf-8"))["items"]
        watch = {x["id"]: x["group"] for x in wl}
        watch_names = {x["id"]: x["name"] for x in wl}
    except FileNotFoundError:
        watch, watch_names = {}, {}
    has_watch = db.execute("SELECT name FROM sqlite_master WHERE name = 'watch_hourly'").fetchone()
    watch_series: dict[int, list[tuple[str, int, int]]] = defaultdict(list)
    if has_watch:
        for item, snap, price, qty in db.execute(
            "SELECT item, snapshot, price, quantity FROM watch_hourly ORDER BY item, snapshot"
        ):
            watch_series[item].append((snap, price, qty))
        for item, series in watch_series.items():
            # Our scan and the API refill can stamp the same Blizzard snapshot a few seconds apart.
            merged: list[tuple[str, int, int]] = []
            for row in series:
                if merged and iso_to_epoch(row[0]) - iso_to_epoch(merged[-1][0]) < 900:
                    merged[-1] = row
                else:
                    merged.append(row)
            hourly[item] = merged

    daily: dict[int, list] = defaultdict(list)
    for row in db.execute(
        "SELECT item, day, open, high, low, close, avg_qty FROM daily ORDER BY item, day"
    ):
        daily[row[0]].append([row[1], row[2], row[3], row[4], row[5], round(row[6], 1)])
    if has_watch:
        for item, day, price, qty in db.execute("SELECT item, day, price, quantity FROM watch_daily ORDER BY item, day"):
            if item in watch and not any(d[0] == day for d in daily[item]):
                daily[item].append([day, price, price, price, price, qty])
        for item in watch:
            daily[item].sort()

    # Blizzard full-listing data (optional): better sales estimates and price walls.
    bz_latest: dict[int, tuple] = {}
    bz_sold: dict[int, float] = {}
    bz_book: dict[int, list] = {}
    if db.execute("SELECT name FROM sqlite_master WHERE name = 'bz_items'").fetchone():
        bsnaps = [r[0] for r in db.execute("SELECT snapshot FROM bz_snapshots ORDER BY snapshot")]
        if bsnaps and iso_to_epoch(latest) - iso_to_epoch(bsnaps[-1]) < 3 * 3600:
            lb = bsnaps[-1]
            for row in db.execute(
                "SELECT item, listings, quantity, floor, qty_5, qty_10, qty_20, short, medium, long, very_long "
                "FROM bz_items WHERE snapshot = ?", (lb,)
            ):
                bz_latest[row[0]] = row[1:]
            b7 = [x for x in bsnaps if x >= cut7]
            scored = db.execute(
                "SELECT COUNT(*) FROM bz_snapshots s WHERE s.snapshot >= ? AND EXISTS "
                "(SELECT 1 FROM bz_items i WHERE i.snapshot = s.snapshot AND i.sold_qty IS NOT NULL)", (cut7,)
            ).fetchone()[0]
            if scored >= 6:
                span = max((iso_to_epoch(b7[-1]) - iso_to_epoch(b7[0])) / 86400, 1 / 24)
                for item, sq in db.execute(
                    "SELECT item, SUM(sold_qty) FROM bz_items WHERE snapshot >= ? GROUP BY item", (cut7,)
                ):
                    bz_sold[item] = (sq or 0) / span
            for item, unit, qty in db.execute(
                "SELECT item, unit, SUM(quantity) FROM bz_listings WHERE snapshot = ? AND unit IS NOT NULL "
                "GROUP BY item, unit ORDER BY item, unit", (lb,)
            ):
                bz_book.setdefault(item, []).append([unit, qty])

    rows = []
    buckets: dict[int, dict] = defaultdict(dict)
    for item, series in hourly.items():
        recent = [x for x in series if x[0] >= cut7]
        if not recent:
            continue
        last_snap, price, qty = series[-1]
        listed_now = last_snap == latest and qty > 0
        is_watch = item in watch_series
        timeline = [s for s, _, _ in recent] if is_watch else snaps7

        prices7 = [p for _, p, q in recent if q > 0] or [p for _, p, _ in recent]
        cut30 = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")
        prices30 = [p for s, p, q in series if s >= cut30 and q > 0] or [p for s, p, _ in series if s >= cut30]
        med7 = statistics.median(prices7)
        med30 = statistics.median(prices30)

        # Estimated sales: quantity drops between consecutive snapshots (missing = 0 listed).
        sold = 0
        prev_q = None
        by_snap = {s: q for s, _, q in recent}
        for s in timeline:
            q = by_snap.get(s, 0)
            if prev_q is not None and q < prev_q:
                sold += prev_q - q
            prev_q = q
        span_days = max((iso_to_epoch(timeline[-1]) - iso_to_epoch(timeline[0])) / 86400, 1 / 24)
        sold_day = sold / span_days if len(timeline) > 1 else None

        sold_src = "drops"
        if item in bz_sold:
            sold_day, sold_src = bz_sold[item], "listings"
        discount = (1 - price / med7) if listed_now and med7 else None
        score = None
        if discount is not None and sold_day is not None and len(prices7) >= MIN_SAMPLES:
            score = discount * math.log10(1 + sold_day)

        meta = names.get(str(item))
        if item in watch_names:  # watchlist names win (Forever renamed some items)
            meta = [watch_names[item], meta[1] if meta else 1, meta[2] if meta else "Consumable" if watch[item] == "Flask" else "Trade Goods",
                    meta[3] if meta else watch[item]]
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
            "pres": round(sum(1 for _, _, q in recent if q > 0) / len(timeline), 3),
            "w": watch.get(item),
            "ss": sold_src,
            "score": round(score, 4) if score is not None else None,
            "n7": len(prices7),
        })
        bl = bz_latest.get(item)
        if bl:
            rows[-1]["bz"] = {"listings": bl[0], "q5": bl[3], "q10": bl[4], "q20": bl[5],
                              "tl": [bl[6], bl[7], bl[8], bl[9]]}
        book = bz_book.get(item)
        if book and med7:
            under = [(u, q) for u, q in book if u <= med7 * 0.9]
            rows[-1]["u90"] = [sum(q for _, q in under), sum(u * q for u, q in under)]
        buckets[item % BUCKETS][item] = {
            "b": book[:40] if book else None,
            "h": [[iso_to_epoch(s), p, q] for s, p, q in series],
            "d": daily.get(item, []),
        }

    # Material cost, other auction houses and your Auctionator uploads (dashboard/extras.py).
    sys.path.insert(0, HERE)
    import extras  # noqa: E402
    extra = extras.enrich(db, rows, buckets, BUCKETS)
    with open(os.path.join(out, "data", "extras.json"), "w", encoding="utf-8") as f:
        json.dump(extra, f, separators=(",", ":"), ensure_ascii=False)

    index = {
        "label": REGION_LABEL,
        "latest": latest,
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "snapshots": len(snaps),
        "snapshots7": len(snaps7),
        "first": snaps[0],
        "buckets": BUCKETS,
        "watch_count": len(watch),
        "items": rows,
    }
    with open(os.path.join(out, "data", "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, separators=(",", ":"), ensure_ascii=False)
    for b in range(BUCKETS):
        with open(os.path.join(out, "data", "items", f"{b}.json"), "w") as f:
            json.dump(buckets.get(b, {}), f, separators=(",", ":"))
    try:
        print(f"flips: {build_flips(db, out)} picks for today")
    except Exception as e:  # the flip calendar must never block the rest of the dashboard
        print(f"WARNING flip calendar failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        import portfolio  # noqa: E402  (alerts/portfolio.py; build_flips put alerts/ on the path)
        n = portfolio.update(db)
        with open(os.path.join(out, "data", "portfolio.json"), "w", encoding="utf-8") as f:
            json.dump(portfolio.report(db), f, separators=(",", ":"), ensure_ascii=False)
        print(f"portfolio: {n} snapshots traded")
    except Exception as e:  # nor may the paper portfolio
        print(f"WARNING portfolio failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        import addon  # noqa: E402
        print(f"addon: {addon.build(out)} price targets for the in-game alerts")
    except Exception as e:  # the addon files must never block the rest of the dashboard
        print(f"WARNING addon files failed: {type(e).__name__}: {e}", file=sys.stderr)
    n_social = build_social(db, out, watch_names, watch)
    if n_social:
        print(f"social: {n_social} tagged posts/comments in the last 30 days")
    try:
        n_tw = build_twitch(db, out, watch_names)
        if n_tw:
            print(f"twitch: {n_tw} polls in the last 14 days")
    except Exception as e:  # the Twitch panel must never block the rest of the dashboard
        print(f"WARNING twitch panel failed: {type(e).__name__}: {e}", file=sys.stderr)
    n_news = build_news(db, out)
    if n_news:
        print(f"news: {n_news} articles in the last 60 days")
    try:
        n_impact = build_impact(db, out)
        print(f"impact: {n_impact} news forecasts")
    except Exception as e:  # the forecast panel must never block the rest of the dashboard
        print(f"WARNING impact panel failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        n_raids = build_raids(db, out)
        if n_raids:
            print(f"raids: {n_raids} days of Warcraft Logs raid counts")
    except Exception as e:  # the raid panel must never block the rest of the dashboard
        print(f"WARNING raids panel failed: {type(e).__name__}: {e}", file=sys.stderr)
    print(f"built {len(rows)} items from {len(snaps)} snapshots (latest {latest}) into {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
