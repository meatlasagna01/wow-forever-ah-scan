"""Discord alerts and daily summary for the AH flip dashboard.

Runs after dashboard/build.py on each new snapshot. Reads site/data/index.json for
flip metrics and the SQLite DB for 24-hour moves; keeps its own state (cooldowns,
last summary date) in the same DB so it travels with the data branch.

Modes:
  python3 alerts/alerts.py              instant alerts, plus the daily summary once per
                                        day at/after SUMMARY_HOUR (local SUMMARY_TZ)
  python3 alerts/alerts.py --test       post a test message, plus a summary preview

Env:
  DISCORD_WEBHOOK_URL   required (skips quietly when unset)
  AH_DB                 default data/ah.sqlite
  INDEX_JSON            default site/data/index.json
  DASHBOARD_URL         default https://wow-ah-dashboard.pages.dev
  ALERT_CATEGORIES      comma list, default "Consumable"
  ALERT_MIN_DISCOUNT    default 0.20  (20% under 7-day median)
  ALERT_MIN_SOLD        default 20    (estimated units sold per day)
  ALERT_COOLDOWN_HOURS  default 12
  CARD_MIN_DISCOUNT     default 0.25  (Darkmoon cards on the watchlist; other watchlist items use WATCH_MIN_DISCOUNT, 0.10)
  SUMMARY_HOUR          default 9
  SUMMARY_TZ            default America/New_York
  DISCORD_SCOPE         "flips" (default): Discord gets only the daily flip report (how the
                        last picks did, today's picks, raid log activity) and the raid surge
                        alert; no instant price alerts, news, Twitch or price-move lists.
                        "watchlist": watchlist price alerts plus the full watchlist report.
                        "all": the old all-consumables alerts and summary.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
DB_PATH = os.environ.get("AH_DB", "data/ah.sqlite")
INDEX_JSON = os.environ.get("INDEX_JSON", "site/data/index.json")
DASH = os.environ.get("DASHBOARD_URL", "https://wow-ah-dashboard.pages.dev").rstrip("/")
CATEGORIES = {c.strip() for c in os.environ.get("ALERT_CATEGORIES", "Consumable").split(",") if c.strip()}
MIN_DISC = float(os.environ.get("ALERT_MIN_DISCOUNT", "0.20"))
MIN_SOLD = float(os.environ.get("ALERT_MIN_SOLD", "20"))
COOLDOWN_H = float(os.environ.get("ALERT_COOLDOWN_HOURS", "12"))
SUMMARY_HOUR = int(os.environ.get("SUMMARY_HOUR", "9"))
TZ = ZoneInfo(os.environ.get("SUMMARY_TZ", "America/New_York"))
MIN_SAMPLES = 24
WATCH_MIN_DISC = float(os.environ.get("WATCH_MIN_DISCOUNT", "0.10"))
# Groups with few listings, where one cheap post moves the price, need a bigger discount to alert.
WATCH_GROUP_MIN_DISC = {"Darkmoon card": float(os.environ.get("CARD_MIN_DISCOUNT", "0.25"))}
WATCH_COOLDOWN_H = float(os.environ.get("WATCH_COOLDOWN_HOURS", "6"))
SCOPE = os.environ.get("DISCORD_SCOPE", "flips").strip().lower()
WATCH_ONLY = SCOPE != "all"
FLIPS_ONLY = SCOPE not in ("watchlist", "all")

GREEN, RED, GOLD, GREY = 0x2FBF71, 0xE5534B, 0xD9A441, 0x8A92A3


def gold(c: int | None) -> str:
    if c is None:
        return "–"
    g, s, cp = c // 10000, (c % 10000) // 100, c % 100
    if g >= 1000:
        return f"{g:,}g"
    if g:
        return f"{g}g {s}s"
    if s:
        return f"{s}s {cp}c"
    return f"{cp}c"


def clip(text: str, limit: int) -> str:
    """Cut at a line break so a long list never breaks a Discord limit."""
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    return cut + "\n…"


def name(r: dict) -> str:
    return r.get("n") or f"Item {r['id']}"


def link(r: dict) -> str:
    return f"[{name(r)}]({DASH}/#item={r['id']})"


def post(payload: dict) -> None:
    payload.setdefault("allowed_mentions", {"parse": []})
    payload.setdefault("username", "AH Flip Scanner")
    req = urllib.request.Request(
        WEBHOOK,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "DiscordBot (personal-ah-scanner, 1.0)"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as e:
        print(f"Discord error {e.code}: {e.read()[:300]!r}", file=sys.stderr)
        raise


def setup_state(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS alert_log (item INTEGER PRIMARY KEY, sent_at TEXT, price INTEGER);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """
    )


def in_scope(r: dict) -> bool:
    return not CATEGORIES or r.get("c") in CATEGORIES


def instant_alerts(db: sqlite3.Connection, index: dict) -> int:
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=COOLDOWN_H)).isoformat()
    recent = {row[0] for row in db.execute("SELECT item FROM alert_log WHERE sent_at >= ?", (cutoff,))}
    wcut = (now - timedelta(hours=WATCH_COOLDOWN_H)).isoformat()
    wrecent = {row[0] for row in db.execute("SELECT item FROM alert_log WHERE sent_at >= ?", (wcut,))}
    watch_hits = [
        r for r in index["items"]
        if r.get("w") and r.get("price") and r.get("disc") is not None and r["n7"] >= MIN_SAMPLES
        and r["disc"] >= WATCH_GROUP_MIN_DISC.get(r["w"], WATCH_MIN_DISC) and r["id"] not in wrecent
    ]
    watch_hits.sort(key=lambda r: r["disc"], reverse=True)
    hits = [
        r for r in index["items"]
        if not r.get("w") and in_scope(r) and r.get("price") and r.get("disc") is not None and r.get("sold") is not None
        and r["n7"] >= MIN_SAMPLES and r["disc"] >= MIN_DISC and r["sold"] >= MIN_SOLD
        and r["id"] not in recent
    ]
    hits.sort(key=lambda r: r.get("score") or 0, reverse=True)
    hits = [] if WATCH_ONLY else hits[:10]
    if watch_hits:
        post({"embeds": [{
            "title": f"⭐ Watchlist: {len(watch_hits)} below normal",
            "description": clip("\n".join(
                f"**{link(r)}** {gold(r['price'])}, **{r['disc'] * 100:.0f}% under** its 7d median {gold(r['med7'])} · "
                f"{r['qty']:,} listed" + (f" · ~{r['sold']:,.0f} sold/day" if r.get("sold") is not None else "")
                + (f" · {r['u90'][0]:,} units under 90% of median ({gold(r['u90'][1])} to buy all)" if r.get("u90") and r["u90"][0] else "")
                for r in watch_hits[:10]), 4000),
            "color": GOLD,
            "footer": {"text": f"Snapshot {index['latest']} · {index['label']}"},
        }]})
    if not hits:
        if watch_hits:
            with db:
                db.executemany("INSERT OR REPLACE INTO alert_log VALUES (?,?,?)",
                               [(r["id"], now.isoformat(), r["price"]) for r in watch_hits[:10]])
        return len(watch_hits[:10])
    lines = [
        f"**{link(r)}** {gold(r['price'])}, **{r['disc'] * 100:.0f}% under** its 7d median {gold(r['med7'])} · "
        f"~{r['sold']:,.0f} sold/day · {r['qty']:,} listed"
        for r in hits
    ]
    post({"embeds": [{
        "title": f"🟢 {len(hits)} buy alert{'s' if len(hits) > 1 else ''}",
        "description": clip("\n".join(lines), 4000),
        "color": GREEN,
        "footer": {"text": f"Snapshot {index['latest']} · {index['label']}"},
    }]})
    with db:
        db.executemany(
            "INSERT OR REPLACE INTO alert_log VALUES (?,?,?)",
            [(r["id"], now.isoformat(), r["price"]) for r in hits + watch_hits[:10]],
        )
    return len(hits) + len(watch_hits[:10])


def moves_24h(db: sqlite3.Connection, latest: str) -> dict[int, int]:
    """Price ~24h before the latest snapshot, per item."""
    t = datetime.fromisoformat(latest.replace("Z", "+00:00")) - timedelta(hours=24)
    row = db.execute(
        "SELECT snapshot FROM snapshots WHERE snapshot <= ? ORDER BY snapshot DESC LIMIT 1",
        (t.isoformat().replace("+00:00", "Z"),),
    ).fetchone()
    if not row:
        return {}
    return dict(db.execute("SELECT item, price FROM prices WHERE snapshot = ?", (row[0],)).fetchall())


def pct(v: float | None) -> str:
    return "–" if v is None else f"{v * 100:+.0f}%"


def send_embeds(header: str, embeds: list[dict]) -> None:
    """Discord caps a message at 6,000 characters across all embeds, so pack embeds into
    as many messages as needed, and never let one bad message stop the rest."""
    for e in embeds:
        e["description"] = clip(e.get("description", ""), 4000)
    batches, cur, size = [], [], 0
    for e in embeds:
        n = len(e.get("title", "")) + len(e["description"])
        if cur and (size + n > 5500 or len(cur) == 10):
            batches.append(cur); cur, size = [], 0
        cur.append(e); size += n
    if cur:
        batches.append(cur)
    failed = 0
    for i, b in enumerate(batches):
        try:
            post({"content": header, "embeds": b} if i == 0 else {"embeds": b})
        except urllib.error.HTTPError:
            failed += 1
    if failed:
        print(f"summary: {failed} of {len(batches)} messages failed", file=sys.stderr)


def watch_report(db: sqlite3.Connection, index: dict, preview: bool = False) -> None:
    """Daily watchlist-only report: today's flip plan (buy and sell windows in ET) and movements."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import flips  # noqa: E402
    rows = {r["id"]: r for r in index["items"] if r.get("w")}
    wl = flips.watchlist()
    ids = [x["id"] for x in wl]
    now_utc = datetime.now(timezone.utc)
    today = now_utc.astimezone(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    flips.setup(db)
    try:
        flips.backfill(db, ids, now_utc)   # only does work the first time, or after missed days
        flips.grade(db)
    except Exception as e:  # the track record must never block the report
        print(f"WARNING flip grading failed: {type(e).__name__}: {e}", file=sys.stderr)
    tr = flips.track(db, today)
    plans = flips.plan_all(db, ids, now_utc)
    if not preview:
        flips.save(db, today, plans)
    mv = {}
    for i in ids:
        try:
            mv[i] = flips.moves(db, i)
        except Exception as e:
            print(f"WARNING moves for {i} failed: {type(e).__name__}: {e}", file=sys.stderr)
    names = {x["id"]: rows.get(x["id"], {}).get("n") or x["name"] for x in wl}
    weekday = datetime.now(TZ).strftime("%A")

    def lnk(i: int) -> str:
        return f"[{names[i]}]({DASH}/#item={i})"

    def plan_line(i: int) -> str:
        p, r, m = plans[i], rows.get(i, {}), mv.get(i, {})
        won = round(p["hit"] * p["days"])
        tonight = ("" if p["buy_h"] >= flips.REPORT_HOUR else " (tonight)" if p["buy_h"] < 5 else " (tomorrow morning)")
        line = (f"**{lnk(i)}** buy **{flips.window_label(p['buy_h'])}**{tonight} at or under {gold(p['buy_at'])}, "
                f"sell **{flips.window_label(p['sell_h'])}** around {gold(p['sell_at'])} · "
                f"expect **{p['pred'] * 100:+.0f}%** after the 5% cut · history: worked {won} of {p['days']} days")
        if p.get("wnet") is not None:
            line += f", {p['wwon']} of {p['wdays']} past {weekday}s"
        if p.get("rec_n"):
            line += f" · our picks: {p['rec_won']} of {p['rec_n']} made money"
        extra = []
        now = m.get("price") or r.get("price")
        if now and now <= p["buy_at"]:
            extra.append(f"now {gold(now)}, already at buy price")
        if r.get("sold") is not None:
            extra.append(f"~{r['sold']:,.0f} sell a day")
        if m.get("qty") is not None:
            extra.append(f"{m['qty']:,} listed")
        return line + (" · " + ", ".join(extra) if extra else "")

    def result_line(row: tuple) -> str:
        item, bs, ss, buy_at, sell_at, pred, rb, rs, actual, filled, graded = row
        bh, sh = int(bs[11:13]), int(ss[11:13])
        head = f"{lnk(item)} {flips.window_label(bh)} → {flips.window_label(sh)}"
        if not graded:
            return f"⏳ {head}: still running"
        if graded == 2:
            return f"❔ {head}: no prices in a window"
        if not filled:
            return (f"⏸️ {head}: no buy, price stayed above the target ({gold(round(rb))} vs {gold(buy_at)}); "
                    f"would have been {actual * 100:+.0f}%")
        mark = "✅" if actual > 0 else "❌"
        return (f"{mark} {head}: bought {gold(round(rb))}, sold {gold(round(rs))} → **{actual * 100:+.0f}%** "
                f"(expected {pred * 100:+.0f}%)")

    groups = [g for g in dict.fromkeys(x["group"] for x in wl)]
    embeds = []
    # How the last plan did. Picks graded so far cover the previous days the report ran.
    prev_day = next((today - timedelta(days=k) for k in range(1, 8) if flips.day_results(db, today - timedelta(days=k))), None)
    if prev_day:
        res = flips.day_results(db, prev_day)
        done = [r for r in res if r[10] == 1 and r[9]]
        head = f"{prev_day:%A}: {len(res)} picks"
        if done:
            head += (f", {len(done)} bought at target, **{sum(r[8] > 0 for r in done)} made money**, "
                     f"average **{sum(r[8] for r in done) / len(done) * 100:+.1f}%** "
                     f"(expected {sum(r[5] for r in done) / len(done) * 100:+.1f}%)")
        skipped = sum(1 for r in res if r[10] == 1 and not r[9])
        if skipped:
            head += f", {skipped} skipped (never reached the buy price)"
        foot = ""
        if tr["n"]:
            foot = (f"\nLast {flips.TRACK_DAYS} days: {tr['won']} of {tr['n']} trades made money, average "
                    f"{tr['avg'] * 100:+.1f}%. Expected profits below are scaled to {tr['calib'] * 100:.0f}% of the "
                    f"historical swing to match that, items whose picks keep losing are benched, and proven items rank higher.")
        embeds.append({"title": f"📋 How {prev_day:%A}'s picks did", "color": GOLD,
                       "description": head + ".\n" + "\n".join(result_line(r) for r in res[:15]) + foot})
    ok_all = [i for i, p in plans.items() if p and p["ok"]]
    if ok_all:
        buy_hours = [plans[i]["buy_h"] for i in ok_all]
        sell_hours = [plans[i]["sell_h"] for i in ok_all]
        top_b = max(set(buy_hours), key=buy_hours.count)
        top_s = max(set(sell_hours), key=sell_hours.count)
        early = [i for i in ok_all if 5 <= plans[i]["buy_h"] <= 10]
        txt = (f"Plan for today ({weekday}), from the last {flips.LOOKBACK_DAYS} days with extra weight on past {weekday}s. "
               f"Most common pattern across {len(ok_all)} watchlist items with a steady swing: cheapest "
               f"**{flips.window_label(top_b)}**, priciest **{flips.window_label(top_s)}** (ET), when most raids run. ")
        txt += (("Early-morning buys work best only for " + ", ".join(lnk(i) for i in early[:6]) + ".")
                if early else "No item is reliably cheapest in the early morning; mid-to-late afternoon is the dip.")
        embeds.append({"title": "🕒 When to buy and sell today", "description": txt, "color": GOLD})
    else:
        embeds.append({"title": "🕒 When to buy and sell today", "color": GREY,
                       "description": "Not enough hourly history yet for a reliable daily buy and sell pattern."})
    for grp, title in (("Flask", "🎯 Flask flips today"), ("Herb", "🌿 Herb flips today")):
        gids = [x["id"] for x in wl if x["group"] == grp]
        ok = sorted([i for i in gids if plans.get(i) and plans[i]["ok"]], key=lambda i: -plans[i]["score"])
        benched = [i for i in gids if plans.get(i) and plans[i].get("benched")]
        rest = [i for i in gids if i not in ok and i not in benched]
        desc = "\n".join(plan_line(i) for i in ok) or "No steady daily swing worth flipping right now."
        if benched:
            desc += "\nBenched, recent picks lost money: " + ", ".join(
                f"{names[i]} ({plans[i]['rec_won']} of {plans[i]['rec_n']})" for i in benched)
        if rest:
            desc += "\nNo reliable daily swing: " + ", ".join(names[i] for i in rest)
        embeds.append({"title": title, "description": desc, "color": GREEN})
    others = sorted([i for i, p in plans.items() if p and p["ok"]
                     and next(x["group"] for x in wl if x["id"] == i) not in ("Flask", "Herb")],
                    key=lambda i: -plans[i]["score"])
    if others:
        embeds.append({"title": "🧪 Other watchlist flips today", "color": GREEN,
                       "description": "\n".join(plan_line(i) for i in others[:8])})

    def move_line(i: int) -> str:
        m, r = mv.get(i, {}), rows.get(i, {})
        if not m:
            return f"{lnk(i)} none listed"
        vs = ""
        if r.get("disc") is not None:
            vs = f" · {abs(r['disc']) * 100:.0f}% {'under' if r['disc'] >= 0 else 'over'} 7d median"
        return f"{lnk(i)} {gold(m['price'])} · 24h {pct(m.get('d1'))} · 7d {pct(m.get('d7'))}{vs} · {m['qty']:,} listed"

    for grp in ([] if FLIPS_ONLY else groups):
        ids = [x["id"] for x in wl if x["group"] == grp]
        if grp not in ("Flask", "Herb"):
            # Only notable moves for the supply-chain groups, to keep the report short.
            ids = [i for i in ids if mv.get(i) and abs(mv[i].get("d1") or 0) >= 0.15]
        if ids:
            embeds.append({"title": f"📊 {grp}s: price moves" + ("" if grp in ("Flask", "Herb") else " (15%+ in 24h only)"),
                           "description": "\n".join(move_line(i) for i in ids), "color": GOLD})
    under = sorted([r for r in rows.values() if r.get("mat") and r.get("price") and r["mat"].get("dump")],
                   key=lambda r: r["mat"]["r"])
    if under and not FLIPS_ONLY:
        embeds.append({
            "title": "🧪 Listed below material cost (likely dumped: cheap buys)",
            "description": "\n".join(
                f"{link(r)} {gold(r['price'])} vs materials {gold(r['mat']['cost'])} ({(1 - r['mat']['r']) * 100:.0f}% under)"
                for r in under[:10]),
            "color": GREEN,
        })
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "collector"))
        import raids  # noqa: E402
        rl = raids.summary_lines(db)
        if rl:
            embeds.append({"title": "⚔️ Raid demand (Warcraft Logs)", "description": "\n".join(rl), "color": GOLD})
    except Exception as e:  # raid lines must never block the report
        print(f"WARNING raid lines failed: {type(e).__name__}: {e}", file=sys.stderr)
    local = datetime.now(TZ).strftime("%A %b %-d")
    header = (f"**{'[Preview] ' if preview else ''}Daily {'flip' if FLIPS_ONLY else 'watchlist'} report, {local}** · times are "
              f"{TZ.key.split('/')[-1].replace('_', ' ')} time · prices from the last {flips.LOOKBACK_DAYS} days, "
              f"not a guarantee · [open dashboard]({DASH})")
    send_embeds(header, embeds)


def summary(db: sqlite3.Connection, index: dict, preview: bool = False) -> None:
    if WATCH_ONLY:
        return watch_report(db, index, preview)
    items = [r for r in index["items"] if in_scope(r) and r.get("price")]
    scope = ", ".join(sorted(CATEGORIES)) or "all items"
    embeds = []
    wl = sorted([r for r in index["items"] if r.get("w")], key=lambda r: (r["w"], -(r.get("disc") or -9)))
    if wl:
        def wline(r):
            p = gold(r["price"]) if r.get("price") else "none listed"
            d = ""
            if r.get("disc") is not None:
                word = "under" if r["disc"] >= 0 else "over"
                d = f" · {abs(r['disc']) * 100:.0f}% {word} {gold(r['med7'])}"
            return f"{link(r)} {p}{d} · {r['qty']:,} listed"
        for grp in sorted({r["w"] for r in wl}):
            embeds.append({
                "title": f"⭐ Watchlist: {grp}s",
                "description": "\n".join(wline(r) for r in wl if r["w"] == grp)[:4000],
                "color": GOLD,
            })
    if index["snapshots7"] < MIN_SAMPLES:
        embeds.append({
            "title": "Still collecting data",
            "description": f"{index['snapshots7']} hourly snapshots so far. Buy and sell picks start after "
                           f"{MIN_SAMPLES} (about a day).",
            "color": GREY,
        })
    else:
        liquid = [r for r in items if (r.get("sold") or 0) >= MIN_SOLD and r["n7"] >= MIN_SAMPLES]
        buys = sorted([r for r in liquid if (r.get("disc") or 0) > 0], key=lambda r: r.get("score") or 0, reverse=True)[:10]
        sells = sorted([r for r in liquid if (r.get("disc") or 0) < 0], key=lambda r: r["disc"])[:10]
        embeds.append({
            "title": "🟢 Best buys right now",
            "description": "\n".join(
                f"{link(r)} {gold(r['price'])} · {r['disc'] * 100:.0f}% under {gold(r['med7'])} · ~{r['sold']:,.0f}/day"
                for r in buys) or "Nothing notably under its usual price.",
            "color": GREEN,
        })
        embeds.append({
            "title": "🔴 Priced above normal (good time to sell)",
            "description": "\n".join(
                f"{link(r)} {gold(r['price'])} · {-r['disc'] * 100:.0f}% over {gold(r['med7'])} · ~{r['sold']:,.0f}/day"
                for r in sells) or "Nothing notably above its usual price.",
            "color": RED,
        })
    prev = moves_24h(db, index["latest"])
    if prev:
        moved = []
        for r in items:
            p0 = prev.get(r["id"])
            if p0 and (r.get("sold") or 0) >= MIN_SOLD:
                moved.append((r["price"] / p0 - 1, r, p0))
        moved.sort(key=lambda x: abs(x[0]), reverse=True)
        embeds.append({
            "title": "📈 Biggest 24-hour moves",
            "description": "\n".join(
                f"{link(r)} {gold(p0)} → {gold(r['price'])} ({ch * 100:+.0f}%)" for ch, r, p0 in moved[:10]
            ) or "No big moves.",
            "color": GOLD,
        })
    under = sorted([r for r in index["items"] if r.get("mat") and r.get("price") and r["mat"].get("dump")],
                   key=lambda r: r["mat"]["r"])
    if under:
        embeds.append({
            "title": "🧪 Listed below material cost (likely dumped: cheap buys)",
            "description": "\n".join(
                f"{link(r)} {gold(r['price'])} vs materials {gold(r['mat']['cost'])} ({(1 - r['mat']['r']) * 100:.0f}% under; "
                f"usually {abs(1 - r['mat']['r7']) * 100:.0f}% {'under' if r['mat']['r7'] < 1 else 'over'})"
                for r in under[:10]),
            "color": GREEN,
        })
    lead = sorted([r for r in index["items"] if r.get("xah") and r["xah"].get("lead")],
                  key=lambda r: -abs(r["xah"]["lead"]))
    if lead:
        embeds.append({
            "title": "🌐 Other auction houses moved first (last 6h)",
            "description": "\n".join(
                f"{link(r)} others {r['xah']['o6']:+.0f}%, ours {r['xah']['m6']:+.0f}% · ours is "
                f"{(r['xah']['vs'] - 1) * 100:+.0f}% vs their median" for r in lead[:10]),
            "color": GOLD,
        })
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "collector"))
        import impact  # noqa: E402
        cal = impact.upcoming_lines(impact.Ctx(db), days=7)
        if cal:
            embeds.append({"title": "📅 Coming up this week", "description": "\n".join(cal), "color": GOLD})
    except Exception as e:  # the calendar must never block the summary
        print(f"WARNING calendar lines failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "collector"))
        import raids  # noqa: E402
        rl = raids.summary_lines(db)
        if rl:
            embeds.append({"title": "⚔️ Raid demand (Warcraft Logs)", "description": "\n".join(rl), "color": GOLD})
    except Exception as e:  # raid lines must never block the summary
        print(f"WARNING raid lines failed: {type(e).__name__}: {e}", file=sys.stderr)
    local = datetime.now(TZ).strftime("%A %b %-d")
    header = (f"**{'[Preview] ' if preview else ''}Daily AH summary, {local}** · {scope} · "
              f"[open dashboard]({DASH})")
    send_embeds(header, embeds)


def main() -> int:
    if not WEBHOOK:
        print("DISCORD_WEBHOOK_URL not set, skipping alerts")
        return 0
    test = "--test" in sys.argv
    index = json.load(open(INDEX_JSON, encoding="utf-8"))
    db = sqlite3.connect(DB_PATH)
    setup_state(db)
    if test:
        scope = "your watchlist only" if WATCH_ONLY else ", ".join(sorted(CATEGORIES))
        post({"content": f"✅ Test from AH Flip Scanner. Only the daily flip report and raid log activity will land here. "
                         f"Daily report at {SUMMARY_HOUR}:00 {TZ.key}."} if FLIPS_ONLY else
             {"content": f"✅ Test from AH Flip Scanner. Alerts for **{scope}** will land here. "
                         + (f"Rule: ≥{WATCH_MIN_DISC * 100:.0f}% under 7-day median, max once per {WATCH_COOLDOWN_H:.0f}h per item. "
                            if WATCH_ONLY else
                            f"Rules: ≥{MIN_DISC * 100:.0f}% under 7-day median and ≥{MIN_SOLD:.0f} sold/day, "
                            f"max once per {COOLDOWN_H:.0f}h per item. ")
                         + f"Daily report at {SUMMARY_HOUR}:00 {TZ.key}."})
        summary(db, index, preview=True)
        return 0

    if FLIPS_ONLY:
        print("DISCORD_SCOPE=flips: no instant price alerts")
    else:
        n = instant_alerts(db, index)
        print(f"sent {n} instant alerts")

    now_local = datetime.now(TZ)
    today = now_local.date().isoformat()
    row = db.execute("SELECT v FROM meta WHERE k = 'last_summary'").fetchone()
    # Window of 3 hours so a late or missed run still sends it, but never in the evening.
    if SUMMARY_HOUR <= now_local.hour < SUMMARY_HOUR + 3 and (not row or row[0] != today):
        summary(db, index)
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('last_summary', ?)", (today,))
        print("sent daily summary")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
