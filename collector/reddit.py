"""Collect Reddit chatter about the WoW Forever economy through Reddit's official Data API.

Each run pulls new posts (and, where enabled, new comments) from the subreddits in
reddit.json since the previous run, tags each one by item (watchlist names and aliases),
group (flasks, herbs, elixirs), topic (gold, auction house) and tone (shortage, demand,
supply cut, flood, more supply), and stores:

  reddit_posts    tagged posts/comments only (text snippet, link, tags), kept REDDIT_RETENTION_DAYS
  reddit_volume   per hour, subreddit and kind: how many relevant posts/comments arrived (forever)
  reddit_state    per subreddit and kind: newest created time already seen

Untagged text is never stored, only counted. Read-only, app-only OAuth (client_credentials):
no Reddit password is needed.

Env:
  REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET   required (skips quietly when unset)
  REDDIT_USERNAME          optional, only used in the User-Agent Reddit asks for
  AH_DB                    default data/ah.sqlite
  REDDIT_RETENTION_DAYS    default 120

Writes data/reddit_changed when anything new was stored, so the workflow saves the DB.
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
POST_PAGES = 3      # 100 per page
COMMENT_PAGES = 10  # Reddit listings stop at about 1,000 items
FIRST_RUN_HOURS = 24

SCHEMA = """
CREATE TABLE IF NOT EXISTS reddit_posts (
  id TEXT PRIMARY KEY, sub TEXT, kind TEXT, created INTEGER, score INTEGER, comments INTEGER,
  title TEXT, body TEXT, link TEXT, fv INTEGER, items TEXT, tags TEXT, tones TEXT, dir INTEGER
);
CREATE INDEX IF NOT EXISTS reddit_posts_created ON reddit_posts(created);
CREATE TABLE IF NOT EXISTS reddit_volume (
  hour INTEGER, sub TEXT, kind TEXT, n INTEGER, tagged INTEGER, PRIMARY KEY (hour, sub, kind)
);
CREATE TABLE IF NOT EXISTS reddit_state (key TEXT PRIMARY KEY, value REAL);
"""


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


class Reddit:
    def __init__(self, cid: str, secret: str, user: str | None):
        self.ua = f"github-actions:wow-forever-ah-scan:1.0 (by /u/{user or 'unknown'})"
        auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        req = urllib.request.Request(
            "https://www.reddit.com/api/v1/access_token",
            data=b"grant_type=client_credentials",
            headers={"Authorization": f"Basic {auth}", "User-Agent": self.ua},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
        if "access_token" not in body:
            raise RuntimeError(f"Reddit token request failed: {body}")
        self.tok = body["access_token"]

    def get(self, path: str, params: dict) -> dict:
        url = f"https://oauth.reddit.com{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"bearer {self.tok}", "User-Agent": self.ua})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    remaining = float(r.headers.get("X-Ratelimit-Remaining") or 100)
                    data = json.load(r)
                time.sleep(1.0 if remaining > 10 else 6.0)
                return data
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 2:
                    time.sleep(10 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("unreachable")


def fetch_since(api: Reddit, path: str, since: float, pages: int) -> list[dict]:
    out, after = [], None
    for _ in range(pages):
        params = {"limit": 100, "raw_json": 1}
        if after:
            params["after"] = after
        data = api.get(path, params)["data"]
        kids = [c["data"] for c in data.get("children", [])]
        out += [k for k in kids if k.get("created_utc", 0) > since]
        after = data.get("after")
        if not after or not kids or kids[-1].get("created_utc", 0) <= since:
            break
    return out


def main() -> int:
    cid, secret = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    if not cid or not secret:
        print("REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET not set, skipping Reddit.")
        return 0
    db_path = os.environ.get("AH_DB", "data/ah.sqlite")
    keep_days = int(os.environ.get("REDDIT_RETENTION_DAYS", "120"))
    cfg = json.load(open(os.path.join(ROOT, "reddit.json"), encoding="utf-8"))
    m = load_matchers(cfg)

    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    api = Reddit(cid, secret, os.environ.get("REDDIT_USERNAME"))
    now = time.time()
    stored = counted = 0

    for sub in cfg["subreddits"]:
        name = sub["name"]
        kinds = [("p", f"/r/{name}/new", POST_PAGES)]
        if sub.get("comments"):
            kinds.append(("c", f"/r/{name}/comments", COMMENT_PAGES))
        for kind, path, pages in kinds:
            key = f"{name}:{kind}"
            row = db.execute("SELECT value FROM reddit_state WHERE key = ?", (key,)).fetchone()
            since = row[0] if row else now - FIRST_RUN_HOURS * 3600
            try:
                things = fetch_since(api, path, since, pages)
            except urllib.error.HTTPError as e:
                # 403 = private/banned, 404 = no such subreddit; a redirect to search also lands here.
                print(f"WARNING r/{name} {kind}: HTTP {e.code}, skipped", file=sys.stderr)
                continue
            vol: Counter = Counter()
            tagged_vol: Counter = Counter()
            newest = since
            for t in things:
                created = float(t["created_utc"])
                newest = max(newest, created)
                if kind == "p":
                    title, body = t.get("title") or "", t.get("selftext") or ""
                    thread = title
                else:
                    title, body = t.get("link_title") or "", t.get("body") or ""
                    thread = title
                fv = bool(m["forever"].search(f"{thread}\n{body}"))
                if sub.get("require_forever") and not fv:
                    continue
                hour = int(created // 3600 * 3600)
                vol[hour] += 1
                # Comments are tagged on their own text only; the thread title would tag every reply.
                tags = tag(f"{title}\n{body}" if kind == "p" else body, m)
                if not (tags["items"] or tags["tags"]):
                    continue
                tagged_vol[hour] += 1
                db.execute(
                    "INSERT OR REPLACE INTO reddit_posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (t["name"], name, kind, int(created), t.get("score"), t.get("num_comments"),
                     title[:300], body[:600], "https://www.reddit.com" + (t.get("permalink") or ""),
                     int(fv), json.dumps(tags["items"]), json.dumps(tags["tags"]),
                     json.dumps(tags["tones"]), tags["dir"]),
                )
                stored += 1
            for hour, n in vol.items():
                db.execute(
                    "INSERT INTO reddit_volume VALUES (?,?,?,?,?) ON CONFLICT(hour, sub, kind) "
                    "DO UPDATE SET n = n + excluded.n, tagged = tagged + excluded.tagged",
                    (hour, name, kind, n, tagged_vol[hour]),
                )
                counted += n
            db.execute("INSERT OR REPLACE INTO reddit_state VALUES (?, ?)", (key, newest))
            print(f"r/{name} {kind}: {len(things)} new, {sum(vol.values())} relevant, {sum(tagged_vol.values())} tagged")

    cut = int((datetime.now(timezone.utc) - timedelta(days=keep_days)).timestamp())
    db.execute("DELETE FROM reddit_posts WHERE created < ?", (cut,))
    db.commit()
    db.close()
    if stored or counted:
        open(os.path.join(os.path.dirname(db_path) or ".", "reddit_changed"), "w").close()
    print(f"Reddit: {counted} relevant posts/comments counted, {stored} tagged and stored.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
