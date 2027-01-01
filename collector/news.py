"""Track WoW Forever news and blue posts that can move the auction house.

Source: Wowhead's public RSS feed for WoW Forever (https://www.wowhead.com/news/rss/forever,
the newest 40 articles with full text). RSS is published for feed readers, so this is not
scraping. Wowhead writes up every notable Blizzard ("blue") post and hotfix for Forever, so
the same feed covers blue posts. The Blizzard forums themselves are not read: their terms
ban automated access.

Each article is:
  - marked "blue" when it quotes or reports a Blizzard post: it links to the Blizzard forums,
    Blizzard news or Wowhead's blue tracker, or its title matches news.json "blue_title"
    (Blizzard confirms, hotfixes, development notes...).
  - scored for economy impact from news.json "economy" words (title hits count double) plus
    the watchlist items, groups, topics and tones that social.json already defines.
    Score >= "economy_min" is "economy news"; >= "alert_min" also goes to Discord.

Table news_posts keeps every article (a few a day) for NEWS_RETENTION_DAYS (default 365).
Writes data/news_changed when anything new was stored, so the workflow rebuilds and saves.

Env: AH_DB (default data/ah.sqlite), DISCORD_WEBHOOK_URL (optional), NEWS_RETENTION_DAYS.
     DISCORD_SCOPE=flips (default) sends no news to Discord; watchlist sends only articles naming
     a watchlist item or with a Medium/High forecast; all sends every economy article.
"""

from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, HERE)
from social import load_matchers, tag, words_re  # noqa: E402  (same item/tone tagging as chatter)
import impact  # noqa: E402  (price forecasts from how similar news moved prices before)

UA = "wow-forever-ah-scan/1.0 (personal RSS reader, non-commercial)"
DASH = "https://wow-ah-dashboard.pages.dev"
NS = {"content": "http://purl.org/rss/1.0/modules/content/", "dc": "http://purl.org/dc/elements/1.1/"}
# Blizzard sources that make an article a blue post.
BLUE_LINK = re.compile(
    r"https?://(?:\w+\.)?forums\.blizzard\.com/|https?://worldofwarcraft\.blizzard\.com/[\w-]+/news/"
    r"|https?://news\.blizzard\.com/|wowhead\.com/(?:[\w-]+/)?(?:blue-tracker|bluetracker)", re.I)
BLUE_CLASS = re.compile(r'class="[^"]*\b(?:blizzard-quote|blue-?post|quote-blizz|blizzquote)', re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_posts (
  id TEXT PRIMARY KEY, src TEXT, created INTEGER, title TEXT, link TEXT, summary TEXT, category TEXT,
  blue INTEGER, econ INTEGER, words TEXT, items TEXT, tags TEXT, tones TEXT, dir INTEGER,
  alerted INTEGER DEFAULT 0, first_seen INTEGER
);
CREATE INDEX IF NOT EXISTS news_posts_created ON news_posts(created);
CREATE TABLE IF NOT EXISTS news_state (key TEXT PRIMARY KEY, value TEXT);
"""


def strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s or "")
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def fetch(url: str, db: sqlite3.Connection) -> bytes | None:
    """GET with ETag / Last-Modified so an unchanged feed costs Wowhead almost nothing."""
    state = {k: v for k, v in db.execute("SELECT key, value FROM news_state WHERE key LIKE ?", (url + "|%",))}
    headers = {"User-Agent": UA, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.5"}
    if state.get(url + "|etag"):
        headers["If-None-Match"] = state[url + "|etag"]
    if state.get(url + "|lm"):
        headers["If-Modified-Since"] = state[url + "|lm"]
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
                for key, h in (("etag", "ETag"), ("lm", "Last-Modified")):
                    if r.headers.get(h):
                        db.execute("INSERT OR REPLACE INTO news_state VALUES (?, ?)", (f"{url}|{key}", r.headers[h]))
                return body
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return None
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise
    return None


def parse_feed(xml: bytes) -> list[dict]:
    root = ET.fromstring(xml)
    out = []
    for it in root.iter("item"):
        def text(tag: str) -> str:
            el = it.find(tag, NS)
            return (el.text or "").strip() if el is not None else ""
        link = text("link")
        try:
            created = parsedate_to_datetime(text("pubDate")).timestamp()
        except (TypeError, ValueError):
            created = time.time()
        out.append({
            "id": text("guid") or link,
            "title": html.unescape(text("title")),
            "link": link,
            "created": created,
            "category": ", ".join((c.text or "").strip() for c in it.findall("category") if c.text),
            "description": text("description"),
            "content": text("content:encoded"),
        })
    return out


def classify(a: dict, cfg: dict, m: dict, rx: dict) -> dict:
    title = a["title"]
    raw = a["content"] or a["description"]
    body = strip_html(raw)
    summary = strip_html(re.sub(r"(?is)<a\b[^>]*>\s*Continue reading.*?</a>", "", a["description"]))
    blue = bool(rx["blue_title"].search(title) or BLUE_LINK.search(raw) or BLUE_CLASS.search(raw))
    score, words = 0, {}
    for w, (weight, pat) in rx["economy"].items():
        in_title = bool(pat.search(title))
        hits = len(pat.findall(body))
        # A title hit counts fully. In the body, light topics (raids, nerfs...) are in almost every
        # article, so they only count in the title; strong ones count when mentioned more than once.
        pts = 2 * weight if in_title else (weight if hits >= 2 and weight >= 2 else 0)
        if pts:
            score += pts
            words[w] = None
    tags = tag(f"{title}\n{body}", m)
    score += 3 * len(tags["items"]) + len([t for t in tags["tags"] if t not in words])
    if blue and score:
        score += 1  # official word on an economy topic carries more weight than speculation
    return {
        "summary": (summary or body)[:400], "blue": int(blue), "econ": score,
        "words": sorted(words) + [t for t in tags["tags"] if t not in words],
        "items": tags["items"], "tags": tags["tags"], "tones": tags["tones"], "dir": tags["dir"],
    }


def news_embed(row: tuple, names: dict, fc: dict | None, track: dict) -> dict:
    (pid, src, created, title, link, summary, blue, econ, words, items) = row
    items = json.loads(items)
    lines = [summary[:300]]
    if items:
        lines.append("Watchlist: " + ", ".join(f"[{names.get(i, i)}]({DASH}/#item={i})" for i in items[:8])
                     + (f" +{len(items) - 8} more" if len(items) > 8 else ""))
    lines.append("Why flagged: " + ", ".join(json.loads(words)[:8]))
    desc = "\n".join(lines)[:900]
    if fc:
        fl = impact.discord_lines(fc, DASH, track)
        desc += "\n\n" + "\n".join(fl)
        if len(desc) > 3900:
            desc = desc[:3900].rsplit("\n", 1)[0] + "\n…"
    return {
        "title": (("🔵 Blue post: " if blue else "📰 ") + title)[:250], "url": link,
        "description": desc, "color": 0x00AEFF if blue else 0xE0A526,
        "timestamp": datetime.fromtimestamp(created, timezone.utc).isoformat(),
        "footer": {"text": f"{src} · economy score {econ}" + (" · forecast: not financial advice, game gold only"
                                                               if fc else "")},
    }


def discord(webhook: str, embeds: list[dict]) -> None:
    payload = {"username": "AH News Watch", "allowed_mentions": {"parse": []},
               "content": "Economy news for WoW Forever that may move prices:", "embeds": embeds}
    req = urllib.request.Request(webhook, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "DiscordBot (personal-ah-scanner, 1.0)"})
    urllib.request.urlopen(req, timeout=30).read()


def batches(embeds: list[dict], limit: int = 5500) -> list[list[dict]]:
    """Discord allows 10 embeds and 6,000 characters per message."""
    out, cur, size = [], [], 0
    for e in embeds:
        n = len(e["title"]) + len(e["description"]) + len(e["footer"]["text"])
        if cur and (size + n > limit or len(cur) == 10):
            out.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    return out + ([cur] if cur else [])


def main() -> int:
    db_path = os.environ.get("AH_DB", "data/ah.sqlite")
    keep_days = int(os.environ.get("NEWS_RETENTION_DAYS", "365"))
    cfg = json.load(open(os.path.join(ROOT, "news.json"), encoding="utf-8"))
    social_cfg = json.load(open(os.path.join(ROOT, "social.json"), encoding="utf-8"))
    m = load_matchers(social_cfg)
    rx = {
        "blue_title": words_re(cfg["blue_title"]),
        "economy": {label: (int(v["weight"]), words_re(v["words"])) for label, v in cfg["economy"].items()},
    }
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    now = time.time()
    new, failed = 0, False
    new_ids: set[str] = set()
    for feed in cfg["feeds"]:
        try:
            xml = fetch(feed["url"], db)
            if xml is None:
                print(f"{feed['name']}: unchanged")
                continue
            arts = parse_feed(xml)
        except Exception as e:  # a feed outage must never stop the rest of the run
            failed = True
            print(f"WARNING {feed['name']} failed: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        added = 0
        for a in arts:
            if feed.get("require_forever") and not m["forever"].search(f"{a['title']} {a['category']}"):
                continue
            c = classify(a, cfg, m, rx)
            is_new = not db.execute("SELECT 1 FROM news_posts WHERE id = ?", (a["id"],)).fetchone()
            # Articles still in the feed are re-scored each run, so news.json tuning applies to them.
            db.execute("INSERT INTO news_posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?) ON CONFLICT(id) DO UPDATE SET "
                       "title = excluded.title, summary = excluded.summary, blue = excluded.blue, econ = excluded.econ, "
                       "words = excluded.words, items = excluded.items, tags = excluded.tags, tones = excluded.tones, "
                       "dir = excluded.dir", (
                a["id"], feed["name"], int(a["created"]), a["title"][:300], a["link"], c["summary"],
                a["category"], c["blue"], c["econ"], json.dumps(c["words"]), json.dumps(c["items"]),
                json.dumps(c["tags"]), json.dumps(c["tones"]), c["dir"], int(now)))
            added += is_new
            if is_new:
                new_ids.add(a["id"])
        new += added
        db.commit()
        print(f"{feed['name']}: {len(arts)} articles in feed, {added} new")

    # Price forecasts: how similar news moved herbs, flasks and elixirs before (collector/impact.py).
    ctx, track = None, {}
    try:
        ctx = impact.Ctx(db, now)
        made = ctx.run(new_ids)
        track = ctx.track()
        print(f"Impact: {len(made)} new forecasts ({len(made.keys() & new_ids)} live), track record {track}")
    except Exception as e:  # forecasting must never stop news from being saved or sent
        failed = True
        print(f"WARNING impact forecast failed: {type(e).__name__}: {e}", file=sys.stderr)

    def forecast_for(pid: str) -> dict | None:
        if not ctx or pid not in ctx.by_id:
            return None
        try:
            return ctx.forecast(ctx.by_id[pid])
        except Exception as e:
            print(f"WARNING forecast for {pid} failed: {e}", file=sys.stderr)
            return None

    # Discord: new economy articles, plus any article whose forecast has Medium or High confidence.
    # Articles older than alert_max_age_hours are stored but not sent, so the first run doesn't flood.
    scope = os.environ.get("DISCORD_SCOPE", "flips").strip().lower()
    # Default "flips" scope: Discord carries only the daily flip report and raid activity, no news.
    webhook = os.environ.get("DISCORD_WEBHOOK_URL") if scope in ("watchlist", "all") else None
    watch_only = scope != "all"
    rows = db.execute(
        "SELECT id, src, created, title, link, summary, blue, econ, words, items FROM news_posts "
        "WHERE alerted = 0 AND created >= ? ORDER BY created",
        (int(now - cfg["alert_max_age_hours"] * 3600),)).fetchall()
    pending, fcs = [], {}
    for r in rows:
        fcs[r[0]] = fc = forecast_for(r[0])
        strong = fc and any(g["level"] in ("Medium", "High") for g in fc["groups"])
        if watch_only:
            # Only articles that name a watchlist item or carry a Medium/High forecast for a watchlist group.
            if json.loads(r[9] or "[]") or strong:
                pending.append(r)
        elif r[7] >= cfg["alert_min"] or strong:
            pending.append(r)
    if webhook and pending:
        wl = json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]
        names = {x["id"]: x["name"] for x in wl}
        try:
            for batch in batches([news_embed(r, names, fcs.get(r[0]), track) for r in pending]):
                discord(webhook, batch)
            db.executemany("UPDATE news_posts SET alerted = 1 WHERE id = ?", [(r[0],) for r in pending])
            print(f"Discord: sent {len(pending)} news alerts")
        except Exception as e:
            failed = True
            print(f"WARNING Discord news alert failed: {type(e).__name__}: {e}", file=sys.stderr)
    # Never alert later on old unsent ones.
    db.execute("UPDATE news_posts SET alerted = 2 WHERE alerted = 0 AND created < ?",
               (int(now - cfg["alert_max_age_hours"] * 3600),))
    db.execute("DELETE FROM news_posts WHERE created < ?", (int(now - keep_days * 86400),))
    db.commit()
    stats = db.execute("SELECT COUNT(*), SUM(blue), SUM(econ >= ?) FROM news_posts", (cfg["economy_min"],)).fetchone()
    db.close()
    if new:
        open(os.path.join(os.path.dirname(db_path) or ".", "news_changed"), "w").close()
    print(f"News: {new} new articles; stored {stats[0]} ({stats[1] or 0} blue, {stats[2] or 0} economy).")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
