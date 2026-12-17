"""Collect social chatter about the WoW Forever economy through official, free APIs.

Sources (each skipped quietly until its secrets exist; settings in social.json):
  youtube   YouTube Data API v3: finds recent WoW Forever gold/economy videos, then reads
            their new comments. Secret YOUTUBE_API_KEY (free Google Cloud key).
  bluesky   Bluesky's AT Protocol API: searches recent public posts.
            Secrets BSKY_HANDLE and BSKY_APP_PASSWORD (an app password, not the account password).
  reddit    Reddit Data API (app-only OAuth). Reddit closed new app sign-ups on 2026-10-31;
            kept in case access reopens. Secrets REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET.

Every post/comment is tagged by item (watchlist names and aliases), group (flasks, herbs,
elixirs), topic (gold, auction house) and tone (shortage, demand, supply cut, flood, more supply).

Tables:
  social_posts    tagged posts/comments only (text snippet, link, tags), kept SOCIAL_RETENTION_DAYS
  social_volume   per hour, source and kind: how many relevant posts/comments arrived (forever)
  social_seen     ids already counted (14 days), so overlapping fetches never double count
  social_state    cursors (newest time seen per feed, last YouTube search)
  yt_videos       YouTube videos whose comments are being followed

Untagged text is never stored, only counted.
Writes data/social_changed when anything new was stored, so the workflow saves the DB.

Env: AH_DB (default data/ah.sqlite), SOCIAL_RETENTION_DAYS (default 120), plus the secrets above.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
FIRST_RUN_HOURS = 24
UA = "wow-forever-ah-scan/1.0 (personal, non-commercial)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS social_posts (
  id TEXT PRIMARY KEY, src TEXT, kind TEXT, created INTEGER, score INTEGER, comments INTEGER,
  title TEXT, body TEXT, link TEXT, fv INTEGER, items TEXT, tags TEXT, tones TEXT, dir INTEGER
);
CREATE INDEX IF NOT EXISTS social_posts_created ON social_posts(created);
CREATE TABLE IF NOT EXISTS social_volume (
  hour INTEGER, src TEXT, kind TEXT, n INTEGER, tagged INTEGER, PRIMARY KEY (hour, src, kind)
);
CREATE TABLE IF NOT EXISTS social_seen (id TEXT PRIMARY KEY, t INTEGER);
CREATE TABLE IF NOT EXISTS social_state (key TEXT PRIMARY KEY, value REAL);
CREATE TABLE IF NOT EXISTS yt_videos (id TEXT PRIMARY KEY, title TEXT, published INTEGER, channel TEXT);
"""


# ---------- tagging ----------
def words_re(words: list[str]) -> re.Pattern:
    return re.compile(r"(?<![\w'])(?:" + "|".join(words) + r")(?![\w'])", re.I)


def load_matchers(cfg: dict) -> dict:
    wl = json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]
    items = []
    for x in wl:
        aliases = [re.escape(x["name"].lower()).replace("\\'", "'?")]
        core = re.sub(r"^(flask|elixir) of (the )?", "", x["name"].lower())
        if core != x["name"].lower() and " " in core:  # "distilled wisdom", but not "titans"
            aliases.append(re.escape(core))
        aliases += cfg.get("item_aliases", {}).get(str(x["id"]), [])
        items.append((x["id"], x["group"], words_re(aliases)))
    return {
        "items": items,
        "groups": {k: words_re(v) for k, v in cfg.get("groups", {}).items()},
        "topics": {k: words_re(v) for k, v in cfg.get("topics", {}).items()},
        "tones": {k: (v["dir"], words_re(v["words"])) for k, v in cfg.get("tones", {}).items()},
        "forever": words_re(cfg.get("forever_words", ["forever"])),
    }


def tag(text: str, m: dict) -> dict:
    items = [i for i, _, rx in m["items"] if rx.search(text)]
    groups = {g for _, g, rx in m["items"] if rx.search(text)}
    groups |= {g for g, rx in m["groups"].items() if rx.search(text)}
    topics = [t for t, rx in m["topics"].items() if rx.search(text)]
    tones = [t for t, (_, rx) in m["tones"].items() if rx.search(text)]
    d = sum(m["tones"][t][0] for t in tones)
    return {"items": items, "tags": sorted(groups) + topics, "tones": tones, "dir": (d > 0) - (d < 0)}


# ---------- http ----------
def http_json(url: str, headers: dict | None = None, data: bytes | None = None, pause: float = 0.3) -> dict:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.load(r)
            time.sleep(pause)
            return out
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise
    raise RuntimeError("unreachable")


def iso_epoch(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def epoch_iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- store ----------
class Store:
    def __init__(self, db: sqlite3.Connection, m: dict):
        self.db, self.m = db, m
        self.stored = self.counted = 0

    def state(self, key: str, default: float) -> float:
        row = self.db.execute("SELECT value FROM social_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key: str, value: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO social_state VALUES (?, ?)", (key, value))

    def add(self, *, id: str, src: str, kind: str, created: float, title: str, body: str, link: str,
            score=None, comments=None, tag_text: str | None = None, require: re.Pattern | None = None,
            context: str = "") -> None:
        """Count one post/comment (once), and store it if it is about items or the economy."""
        if self.db.execute("SELECT 1 FROM social_seen WHERE id = ?", (id,)).fetchone():
            return
        self.db.execute("INSERT INTO social_seen VALUES (?, ?)", (id, int(created)))
        full = f"{context}\n{title}\n{body}"
        fv = bool(self.m["forever"].search(full))
        if require is not None and not require.search(full):
            return
        hour = int(created // 3600 * 3600)
        tags = tag(tag_text if tag_text is not None else f"{title}\n{body}", self.m)
        hit = bool(tags["items"] or tags["tags"])
        self.db.execute(
            "INSERT INTO social_volume VALUES (?,?,?,1,?) ON CONFLICT(hour, src, kind) "
            "DO UPDATE SET n = n + 1, tagged = tagged + excluded.tagged",
            (hour, src, kind, int(hit)),
        )
        self.counted += 1
        if not hit:
            return
        self.db.execute(
            "INSERT OR REPLACE INTO social_posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (id, src, kind, int(created), score, comments, title[:300], body[:600], link, int(fv),
             json.dumps(tags["items"]), json.dumps(tags["tags"]), json.dumps(tags["tones"]), tags["dir"]),
        )
        self.stored += 1


# ---------- YouTube ----------
def collect_youtube(st: Store, cfg: dict) -> None:
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        print("YOUTUBE_API_KEY not set, skipping YouTube.")
        return
    api = "https://www.googleapis.com/youtube/v3/"
    now = time.time()
    video_days = cfg.get("video_days", 7)

    # 1. Find new videos (search costs 100 quota units, so only every few hours).
    last_search = st.state("yt:search", 0)
    if now - last_search >= cfg.get("search_every_hours", 6) * 3600 - 300:
        after = epoch_iso(max(last_search - 3600, now - video_days * 86400))
        found = 0
        for q in cfg["queries"]:
            res = http_json(api + "search?" + urllib.parse.urlencode({
                "part": "snippet", "q": q, "type": "video", "order": "date", "maxResults": 50,
                "publishedAfter": after, "key": key}))
            for it in res.get("items", []):
                sn = it["snippet"]
                vid = it["id"]["videoId"]
                published = iso_epoch(sn["publishedAt"])
                if not st.m["forever"].search(f"{sn['title']}\n{sn.get('description') or ''}"):
                    continue  # search also returns videos that aren't about Forever
                if st.db.execute("INSERT OR IGNORE INTO yt_videos VALUES (?,?,?,?)",
                                 (vid, sn["title"], int(published), sn.get("channelTitle"))).rowcount:
                    found += 1
                    st.add(id=f"yt:v:{vid}", src="YouTube", kind="p", created=published, title=sn["title"],
                           body=sn.get("description") or "", link=f"https://www.youtube.com/watch?v={vid}",
                           require=st.m["forever"])
        st.set_state("yt:search", now)
        print(f"YouTube: {found} new videos found")

    # 2. Read new comments on recent videos (1 unit per page of 100).
    cut = int(now - video_days * 86400)
    st.db.execute("DELETE FROM yt_videos WHERE published < ?", (cut - 86400,))
    videos = st.db.execute(
        "SELECT id, title FROM yt_videos WHERE published >= ? ORDER BY published DESC LIMIT ?",
        (cut, cfg.get("max_videos", 40)),
    ).fetchall()
    seen = 0
    for vid, title in videos:
        since = st.state(f"yt:c:{vid}", 0)
        newest, token = since, None
        for _ in range(3):
            params = {"part": "snippet", "videoId": vid, "order": "time", "maxResults": 100,
                      "textFormat": "plainText", "key": key}
            if token:
                params["pageToken"] = token
            try:
                res = http_json(api + "commentThreads?" + urllib.parse.urlencode(params), pause=0.1)
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):  # comments disabled or video removed
                    st.db.execute("DELETE FROM yt_videos WHERE id = ?", (vid,))
                    break
                raise
            items = res.get("items", [])
            older = False
            for it in items:
                top = it["snippet"]["topLevelComment"]
                sn = top["snippet"]
                created = iso_epoch(sn["publishedAt"])
                if created <= since:
                    older = True
                    continue
                newest = max(newest, created)
                seen += 1
                text = sn.get("textOriginal") or sn.get("textDisplay") or ""
                st.add(id=f"yt:c:{top['id']}", src="YouTube", kind="c", created=created, title=title,
                       body=text, link=f"https://www.youtube.com/watch?v={vid}&lc={top['id']}",
                       score=sn.get("likeCount"), comments=it["snippet"].get("totalReplyCount"), tag_text=text)
            token = res.get("nextPageToken")
            if older or not token:
                break
        st.set_state(f"yt:c:{vid}", newest)
    print(f"YouTube: {len(videos)} videos followed, {seen} new comments")


# ---------- Bluesky ----------
def collect_bluesky(st: Store, cfg: dict) -> None:
    handle, pw = os.environ.get("BSKY_HANDLE"), os.environ.get("BSKY_APP_PASSWORD")
    if not handle or not pw:
        print("BSKY_HANDLE/BSKY_APP_PASSWORD not set, skipping Bluesky.")
        return
    pds = os.environ.get("BSKY_PDS", "https://bsky.social")
    sess = http_json(f"{pds}/xrpc/com.atproto.server.createSession",
                     headers={"Content-Type": "application/json"},
                     data=json.dumps({"identifier": handle, "password": pw}).encode())
    auth = {"Authorization": f"Bearer {sess['accessJwt']}"}
    require = words_re(cfg.get("require", ["wow", "warcraft", "wowf", "#?wow ?forever"]))
    now = time.time()
    total = 0
    for q in cfg["queries"]:
        key = f"bsky:{q}"
        since = st.state(key, now - FIRST_RUN_HOURS * 3600)
        newest, cursor = since, None
        for _ in range(3):
            params = {"q": q, "sort": "latest", "limit": 100, "since": epoch_iso(since - 600)}
            if cursor:
                params["cursor"] = cursor
            res = http_json(f"{pds}/xrpc/app.bsky.feed.searchPosts?" + urllib.parse.urlencode(params), headers=auth)
            posts = res.get("posts", [])
            for p in posts:
                created = iso_epoch(p.get("indexedAt") or p["record"]["createdAt"])
                newest = max(newest, created)
                rkey = p["uri"].rsplit("/", 1)[-1]
                h = p["author"]["handle"]
                text = p["record"].get("text") or ""
                total += 1
                st.add(id=f"bsky:{p['uri']}", src="Bluesky", kind="p", created=created, title="", body=text,
                       link=f"https://bsky.app/profile/{h}/post/{rkey}", score=p.get("likeCount"),
                       comments=p.get("replyCount"), require=require)
            cursor = res.get("cursor")
            if not cursor or not posts:
                break
        st.set_state(key, newest)
    print(f"Bluesky: {total} posts returned across {len(cfg['queries'])} searches")


# ---------- Reddit ----------
def collect_reddit(st: Store, cfg: dict) -> None:
    cid, secret = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    if not cid or not secret:
        print("REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET not set, skipping Reddit.")
        return
    ua = {"User-Agent": f"github-actions:wow-forever-ah-scan:1.0 (by /u/{os.environ.get('REDDIT_USERNAME') or 'unknown'})"}
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    tok = http_json("https://www.reddit.com/api/v1/access_token", data=b"grant_type=client_credentials",
                    headers={**ua, "Authorization": f"Basic {basic}"})["access_token"]
    auth = {**ua, "Authorization": f"bearer {tok}"}
    now = time.time()
    for sub in cfg["subreddits"]:
        name = sub["name"]
        kinds = [("p", f"/r/{name}/new", 3)] + ([("c", f"/r/{name}/comments", 10)] if sub.get("comments") else [])
        for kind, path, pages in kinds:
            key = f"reddit:{name}:{kind}"
            since = st.state(key, now - FIRST_RUN_HOURS * 3600)
            newest, after, n = since, None, 0
            try:
                for _ in range(pages):
                    params = {"limit": 100, "raw_json": 1, **({"after": after} if after else {})}
                    data = http_json(f"https://oauth.reddit.com{path}?{urllib.parse.urlencode(params)}",
                                     headers=auth, pause=1.0)["data"]
                    kids = [c["data"] for c in data.get("children", [])]
                    for t in kids:
                        created = float(t["created_utc"])
                        if created <= since:
                            continue
                        newest = max(newest, created)
                        n += 1
                        title = (t.get("title") if kind == "p" else t.get("link_title")) or ""
                        body = (t.get("selftext") if kind == "p" else t.get("body")) or ""
                        st.add(id=t["name"], src=f"r/{name}", kind=kind, created=created, title=title, body=body,
                               link="https://www.reddit.com" + (t.get("permalink") or ""), score=t.get("score"),
                               comments=t.get("num_comments"),
                               # A comment is tagged on its own text; the thread title would tag every reply.
                               tag_text=None if kind == "p" else body,
                               require=st.m["forever"] if sub.get("require_forever") else None)
                    after = data.get("after")
                    if not after or not kids or kids[-1].get("created_utc", 0) <= since:
                        break
            except urllib.error.HTTPError as e:
                print(f"WARNING r/{name} {kind}: HTTP {e.code}, skipped", file=sys.stderr)
                continue
            st.set_state(key, newest)
            print(f"r/{name} {kind}: {n} new")


def main() -> int:
    db_path = os.environ.get("AH_DB", "data/ah.sqlite")
    keep_days = int(os.environ.get("SOCIAL_RETENTION_DAYS", "120"))
    cfg = json.load(open(os.path.join(ROOT, "social.json"), encoding="utf-8"))
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    st = Store(db, load_matchers(cfg))
    failed = False
    for name, fn in (("youtube", collect_youtube), ("bluesky", collect_bluesky), ("reddit", collect_reddit)):
        try:
            fn(st, cfg.get(name, {}))
            db.commit()
        except Exception as e:  # one source failing must not lose the others
            db.rollback()
            failed = True
            print(f"WARNING {name} failed: {type(e).__name__}: {e}", file=sys.stderr)
    now = datetime.now(timezone.utc)
    db.execute("DELETE FROM social_posts WHERE created < ?", (int((now - timedelta(days=keep_days)).timestamp()),))
    db.execute("DELETE FROM social_seen WHERE t < ?", (int((now - timedelta(days=14)).timestamp()),))
    db.commit()
    db.close()
    if st.stored or st.counted:
        open(os.path.join(os.path.dirname(db_path) or ".", "social_changed"), "w").close()
    print(f"Social: {st.counted} relevant posts/comments counted, {st.stored} tagged and stored.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
