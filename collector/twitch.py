"""Watch live WoW Forever streams on Twitch for supply signals (free Twitch Helix API).

Each run looks at every live stream in the categories listed in twitch.json (most-watched
first), keeps the WoW Forever ones, and reads their titles and tags for signals:
  farming    farming, herbing, gathering, gold farming, routes      (more supply soon)
  gold       gold making, flipping, auction house, economy talk     (attention)
  crafting   alchemy, flasks, potions, transmutes                    (more consumables soon)
  raid       raiding, progression, world buffs                       (more demand)
plus watchlist items by name (watchlist.json and social.json aliases).

Big streamers starting to farm or talk about gold tends to come before a supply spike, as
viewers copy them. Viewer counts are the weight: 5,000 people watching a Black Lotus farm
matters more than 5 streams with 3 viewers each.

Tables:
  twitch_polls     one row per run: Forever streams and viewers, plus viewers per signal/item (JSON)
  twitch_sessions  one row per stream (Twitch stream id) with a signal or item in its title at
                   any point: streamer, peak viewers, signals, items, first and last seen
  twitch_state     cooldowns and the resolved category ids

Alerts (Discord, DISCORD_WEBHOOK_URL): a big streamer (alerts.min_viewers) goes live or retitles
with a farming, gold or crafting signal or a watchlist item; or farming viewers across all
Forever streams surge (alerts.surge_*). Cooldowns per streamer and for surges.

Secrets: TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET (free app from dev.twitch.tv/console). The app
token is fetched fresh each run and never stored, because the database is in a public repo.
Writes data/twitch_changed after a successful poll so the workflow rebuilds the dashboard.

Env: AH_DB (default data/ah.sqlite), DISCORD_WEBHOOK_URL (optional), TWITCH_DRY_RUN=1 (no Discord).
     DISCORD_SCOPE=flips (default): no Twitch posts; watchlist: only streams naming a watchlist item,
     no surges; all: everything.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, HERE)
from social import load_matchers, words_re  # noqa: E402

DASH = "https://wow-ah-dashboard.pages.dev"
UA = "wow-forever-ah-scan/1.0 (personal, non-commercial)"
ALERT_SIGNALS = ("farming", "gold", "crafting")

SCHEMA = """
CREATE TABLE IF NOT EXISTS twitch_polls (
  t INTEGER PRIMARY KEY, streams INTEGER, viewers INTEGER, scanned INTEGER, keys TEXT
);
CREATE TABLE IF NOT EXISTS twitch_sessions (
  id TEXT PRIMARY KEY, user_id TEXT, login TEXT, name TEXT, lang TEXT, started INTEGER,
  first_seen INTEGER, last_seen INTEGER, viewers INTEGER, peak INTEGER, title TEXT,
  signals TEXT, items TEXT, first_signal INTEGER, alerted INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS twitch_sessions_seen ON twitch_sessions(last_seen);
CREATE TABLE IF NOT EXISTS twitch_state (key TEXT PRIMARY KEY, value TEXT);
"""


# ---------- Twitch API ----------
class Twitch:
    def __init__(self, cid: str, secret: str):
        self.cid = cid
        body = urllib.parse.urlencode({"client_id": cid, "client_secret": secret,
                                       "grant_type": "client_credentials"}).encode()
        req = urllib.request.Request("https://id.twitch.tv/oauth2/token", data=body, method="POST",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.token = json.load(r)["access_token"]
        self.calls = 0

    def get(self, path: str, params: list[tuple[str, str]]) -> dict:
        url = f"https://api.twitch.tv/helix/{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Client-Id": self.cid, "User-Agent": UA,
                                                   "Authorization": f"Bearer {self.token}"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    self.calls += 1
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503) and attempt < 2:
                    reset = e.headers.get("Ratelimit-Reset")
                    wait = max(1, min(30, int(reset) - int(time.time()))) if reset and reset.isdigit() else 5
                    time.sleep(wait * (attempt + 1))
                    continue
                raise
        raise RuntimeError("unreachable")

    def revoke(self) -> None:
        try:
            body = urllib.parse.urlencode({"client_id": self.cid, "token": self.token}).encode()
            urllib.request.urlopen(urllib.request.Request("https://id.twitch.tv/oauth2/revoke", data=body,
                                                          method="POST", headers={"User-Agent": UA}), timeout=15)
        except Exception:
            pass  # the token expires on its own anyway


def resolve_categories(tw: Twitch, names: list[str]) -> dict[str, str]:
    """Category name -> id, via Get Games (unknown names are skipped)."""
    res = tw.get("games", [("name", n) for n in names])
    found = {g["id"]: g["name"] for g in res.get("data", [])}
    missing = [n for n in names if n.lower() not in {v.lower() for v in found.values()}]
    if missing:
        print(f"Twitch: no category named {', '.join(missing)} (skipped)")
    # Also report Forever-looking categories we aren't watching, so twitch.json can be updated.
    try:
        extra = tw.get("search/categories", [("query", "warcraft forever"), ("first", "20")])
        others = [c["name"] for c in extra.get("data", [])
                  if "forever" in c["name"].lower() and c["id"] not in found]
        if others:
            print(f"Twitch: other categories that mention Forever: {', '.join(others)}")
    except urllib.error.HTTPError:
        pass
    return found


def fetch_streams(tw: Twitch, cats: dict[str, str], max_pages: int) -> list[dict]:
    out, seen = [], set()
    for cid, cname in cats.items():
        cursor = None
        for _ in range(max_pages):
            params = [("game_id", cid), ("first", "100"), ("type", "live")]
            if cursor:
                params.append(("after", cursor))
            res = tw.get("streams", params)
            for s in res.get("data", []):
                if s["id"] not in seen:
                    seen.add(s["id"])
                    s["_cat"] = cname
                    out.append(s)
            cursor = (res.get("pagination") or {}).get("cursor")
            if not cursor or not res.get("data"):
                break
    return out


# ---------- classify ----------
def build_matchers(cfg: dict, social_cfg: dict) -> dict:
    m = load_matchers(social_cfg)
    m["signals"] = {k: words_re(v["words"]) for k, v in cfg["signals"].items()}
    return m


def classify(s: dict, m: dict) -> dict | None:
    """Return the stream's signals and items, or None if it isn't a WoW Forever stream."""
    title = s.get("title") or ""
    tags = " ".join(s.get("tags") or [])
    tag_words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tags)  # "WoWForever" -> "Wo W Forever"
    forever = ("forever" in s["_cat"].lower() or m["forever"].search(title)
               or re.search(r"forever", tags, re.I) or m["forever"].search(tag_words))
    if not forever:
        return None
    signals = [k for k, rx in m["signals"].items() if rx.search(title)]
    items = [i for i, _, rx in m["items"] if rx.search(title)]
    groups = {g for i, g, rx in m["items"] if i in items}
    groups = sorted(groups | {g for g, rx in m["groups"].items() if rx.search(title)})
    return {"signals": signals, "items": items, "groups": groups}


def median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


# ---------- Discord ----------
def discord(webhook: str, content: str, embeds: list[dict]) -> None:
    payload = {"username": "AH Twitch Watch", "allowed_mentions": {"parse": []},
               "content": content, "embeds": embeds[:10]}
    req = urllib.request.Request(webhook, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "DiscordBot (personal-ah-scanner, 1.0)"})
    urllib.request.urlopen(req, timeout=30).read()


def stream_embed(s: dict, c: dict, cfg: dict, names: dict, prices: dict) -> dict:
    labels = [cfg["signals"][k]["label"] for k in c["signals"]]
    lines = [f"**{s['viewer_count']:,} viewers** · {s.get('language', '?')} · live since "
             f"<t:{int(iso_epoch(s['started_at']))}:t>"]
    if labels:
        lines.append("Signals: " + ", ".join(labels))
    for i in c["items"][:6]:
        p = prices.get(i)
        lines.append(f"[{names.get(i, i)}]({DASH}/#item={i})" + (f" · now {p}" if p else ""))
    supply = sum(cfg["signals"][k].get("supply", 0) for k in c["signals"])
    if supply > 0 and (c["items"] or c["groups"]):
        lines.append("Watch for more supply on the AH in the next hours (viewers copy farms).")
    return {
        "title": f"🟣 {s['user_name']}: {s['title']}"[:250], "url": f"https://www.twitch.tv/{s['user_login']}",
        "description": "\n".join(lines)[:1500], "color": 0x9146FF,
        "footer": {"text": f"Twitch · {s['_cat']}"},
    }


def iso_epoch(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def fmt_gold(copper: float) -> str:
    g = copper / 10000
    return f"{g:,.0f}g" if g >= 100 else f"{g:,.2f}g"


def latest_prices(db: sqlite3.Connection, ids: list[int]) -> dict:
    """Latest watchlist price per item, if the watch table exists (for alert context)."""
    if not ids or not db.execute("SELECT name FROM sqlite_master WHERE name = 'watch_hourly'").fetchone():
        return {}
    out = {}
    for i in ids:
        row = db.execute("SELECT price FROM watch_hourly WHERE item = ? ORDER BY snapshot DESC LIMIT 1",
                         (i,)).fetchone()
        if row and row[0]:
            out[i] = fmt_gold(row[0])
    return out


# ---------- main ----------
def main() -> int:
    cid, secret = os.environ.get("TWITCH_CLIENT_ID"), os.environ.get("TWITCH_CLIENT_SECRET")
    if not cid or not secret:
        print("TWITCH_CLIENT_ID/TWITCH_CLIENT_SECRET not set, skipping Twitch.")
        return 0
    db_path = os.environ.get("AH_DB", "data/ah.sqlite")
    cfg = json.load(open(os.path.join(ROOT, "twitch.json"), encoding="utf-8"))
    social_cfg = json.load(open(os.path.join(ROOT, "social.json"), encoding="utf-8"))
    m = build_matchers(cfg, social_cfg)
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    now = int(time.time())

    tw = Twitch(cid, secret)
    try:
        cats = resolve_categories(tw, cfg["categories"])
        streams = fetch_streams(tw, cats, cfg.get("max_pages", 20)) if cats else []
    finally:
        tw.revoke()
    print(f"Twitch: {len(streams)} live streams scanned in {', '.join(cats.values()) or 'no category'} "
          f"({tw.calls} API calls)")

    # Classify and aggregate viewers per signal, item and group.
    forever, keys = [], {}
    for s in streams:
        c = classify(s, m)
        if c is None:
            continue
        forever.append((s, c))
        v = s["viewer_count"]
        for k in c["signals"] + [str(i) for i in c["items"]] + c["groups"]:
            cell = keys.setdefault(k, [0, 0])
            cell[0] += v
            cell[1] += 1
    viewers = sum(s["viewer_count"] for s, _ in forever)
    db.execute("INSERT OR REPLACE INTO twitch_polls VALUES (?,?,?,?,?)",
               (now, len(forever), viewers, len(streams), json.dumps(keys, separators=(",", ":"))))

    # Sessions: streams with a signal or item. A retitle that adds a signal counts as new.
    new_signal = []
    for s, c in forever:
        if not (c["signals"] or c["items"]):
            continue
        row = db.execute("SELECT signals, items, peak, first_signal, alerted FROM twitch_sessions WHERE id = ?",
                         (s["id"],)).fetchone()
        sig, items = set(c["signals"]), set(c["items"])
        if row:
            old_sig, old_items = set(json.loads(row[0])), set(json.loads(row[1]))
            sig_all, items_all = sorted(old_sig | sig), sorted(old_items | items)
            added = (sig - old_sig) & set(ALERT_SIGNALS) or (items - old_items)
            db.execute("UPDATE twitch_sessions SET last_seen=?, viewers=?, peak=MAX(peak, ?), title=?, signals=?, "
                       "items=? WHERE id=?", (now, s["viewer_count"], s["viewer_count"], s["title"][:300],
                                             json.dumps(sig_all), json.dumps(items_all), s["id"]))
        else:
            added = (sig & set(ALERT_SIGNALS)) or items
            db.execute("INSERT INTO twitch_sessions (id, user_id, login, name, lang, started, first_seen, last_seen, "
                       "viewers, peak, title, signals, items, first_signal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (s["id"], s["user_id"], s["user_login"], s["user_name"], s.get("language"),
                        int(iso_epoch(s["started_at"])), now, now, s["viewer_count"], s["viewer_count"],
                        s["title"][:300], json.dumps(sorted(sig)), json.dumps(sorted(items)), now))
        if added:
            new_signal.append((s, c))

    # Alerts.
    a = cfg["alerts"]
    scope = os.environ.get("DISCORD_SCOPE", "flips").strip().lower()
    # Default "flips" scope: no Twitch posts in Discord (the dashboard still shows them).
    webhook = (None if os.environ.get("TWITCH_DRY_RUN") or scope not in ("watchlist", "all")
               else os.environ.get("DISCORD_WEBHOOK_URL"))
    state = dict(db.execute("SELECT key, value FROM twitch_state").fetchall())
    wl = json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]
    names = {x["id"]: x["name"] for x in wl}
    watch_only = scope != "all"
    big = [(s, c) for s, c in new_signal
           if s["viewer_count"] >= a["min_viewers"] and (c["items"] or not watch_only)
           and now - float(state.get(f"cool:{s['user_id']}", 0)) >= a["streamer_cooldown_hours"] * 3600]
    big.sort(key=lambda x: -x[0]["viewer_count"])
    big = big[:a["max_stream_alerts_per_run"]]

    # Surge: farming viewers vs the median of past polls at the same hour of day (or all, early on).
    surge = None
    farm_now = keys.get("farming", [0, 0])[0]
    past = db.execute("SELECT t, keys FROM twitch_polls WHERE t >= ? AND t < ?",
                      (now - 7 * 86400, now - 600)).fetchall()
    hist = [(t, json.loads(k).get("farming", [0, 0])[0]) for t, k in past]
    same_hour = [v for t, v in hist if abs(((t - now) / 3600 + 12) % 24 - 12) <= 1.5]
    base = median(same_hour) if len(same_hour) >= 6 else median([v for _, v in hist])
    if (not watch_only and base is not None and len(hist) >= 12 and farm_now >= a["surge_min_viewers"]
            and farm_now >= a["surge_ratio"] * max(base, 50)
            and now - float(state.get("cool:surge", 0)) >= a["surge_cooldown_hours"] * 3600):
        surge = (farm_now, base, keys.get("farming", [0, 0])[1])

    failed = False
    if webhook and (big or surge):
        prices = latest_prices(db, sorted({i for _, c in big for i in c["items"]}))
        embeds = [stream_embed(s, c, cfg, names, prices) for s, c in big]
        if surge:
            top = sorted(((s, c) for s, c in forever if "farming" in c["signals"]),
                         key=lambda x: -x[0]["viewer_count"])[:5]
            lines = [f"**{surge[0]:,} viewers** on {surge[2]} farming streams, "
                     f"{surge[0] / max(surge[1], 1):.1f}× the usual {surge[1]:,.0f} for this time of day."]
            lines += [f"[{s['user_name']}](https://www.twitch.tv/{s['user_login']}) · {s['viewer_count']:,} · "
                      f"{s['title'][:80]}" for s, _ in top]
            embeds.insert(0, {"title": "📈 Farming surge on WoW Forever Twitch", "description": "\n".join(lines),
                              "color": 0xE67E22, "footer": {"text": "More supply often follows within hours"}})
        try:
            discord(webhook, "Twitch: WoW Forever streams that may move supply:", embeds)
            for s, _ in big:
                db.execute("INSERT OR REPLACE INTO twitch_state VALUES (?, ?)", (f"cool:{s['user_id']}", str(now)))
                db.execute("UPDATE twitch_sessions SET alerted = 1 WHERE id = ?", (s["id"],))
            if surge:
                db.execute("INSERT OR REPLACE INTO twitch_state VALUES ('cool:surge', ?)", (str(now),))
            print(f"Discord: sent {len(big)} stream alerts" + (" and a farming surge" if surge else ""))
        except Exception as e:
            failed = True
            print(f"WARNING Discord Twitch alert failed: {type(e).__name__}: {e}", file=sys.stderr)
    elif big or surge:
        print(f"Would alert: {[s['user_name'] for s, _ in big]}" + (f", surge {surge}" if surge else ""))

    keep = now - cfg.get("retention_days", 120) * 86400
    db.execute("DELETE FROM twitch_polls WHERE t < ?", (keep,))
    db.execute("DELETE FROM twitch_sessions WHERE last_seen < ?", (keep,))
    db.commit()
    db.close()
    open(os.path.join(os.path.dirname(db_path) or ".", "twitch_changed"), "w").close()
    tagged = sum(1 for _, c in forever if c["signals"] or c["items"])
    print(f"Twitch: {len(forever)} WoW Forever streams, {viewers:,} viewers; {tagged} with signals; "
          f"farming viewers {farm_now:,}" + (f" (usual {base:,.0f})" if base is not None else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
