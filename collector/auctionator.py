"""Import your Auctionator scans and posting history from its SavedVariables file.

How the file gets here: tools/upload-auctionator.ps1 (runs on your PC in the background) or the
dashboard's upload page puts the newest Auctionator.lua (gzipped) on the repo's `uploads` branch as
a single commit. Each workflow run fetches that branch and calls this script; a commit already
imported is skipped. The file is cumulative, so the newest upload always has everything.

What Auctionator saves (WTF/Account/<account>/SavedVariables/Auctionator.lua):
  AUCTIONATOR_PRICE_DATABASE[realm][itemKey] = {
      m = lowest price in your most recent scan,
      h = {[day] = highest of the lowest prices seen that day},
      l = {[day] = lowest price seen that day},
      a = {[day] = most units seen listed that day} }
      day = days since 2020-01-01 (your PC's local date); itemKey "12345" for normal items
      ("g:id:ilvl" / "gr:id:ilvl" gear and "p:" pets are skipped).
      Newer Auctionator versions (database version 8) store each realm as
      {"<CBOR bytes>", ..., serialized = true}: the item table is CBOR-encoded in one or more strings.
  AUCTIONATOR_POSTING_HISTORY[itemKey] = { {price=, quantity=, time=unix}, ... }  -- your own posts
It does not record sales (TradeSkillMaster's accounting does).

Tables:
  addon_daily(realm, item, day, low, high, avail)    one row per scanned day
  addon_latest(realm, item, price, day, uploaded)     the 'm' price and the newest day it was seen
  addon_posts(item, time, price, quantity)            your auctions as posted
  meta 'addon_import' = commit id of the last imported upload
Daily rows older than ADDON_KEEP_DAYS (60) are dropped, except for watchlist items.

Usage: python3 collector/auctionator.py <Auctionator.lua[.gz]> [commit id]
Env: AH_DB (default data/ah.sqlite)
"""

from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

DB_PATH = os.environ.get("AH_DB", "data/ah.sqlite")
WATCHLIST = os.environ.get("WATCHLIST", "watchlist.json")
KEEP_DAYS = int(os.environ.get("ADDON_KEEP_DAYS", "60"))  # watchlist items are kept forever
DAY0 = date(2020, 1, 1)
# Bump when the importer learns to read more of the file: the same upload is then imported again.
IMPORT_VERSION = "2"

SCHEMA = """
CREATE TABLE IF NOT EXISTS addon_daily (
  realm TEXT NOT NULL, item INTEGER NOT NULL, day TEXT NOT NULL,
  low INTEGER, high INTEGER, avail INTEGER,
  PRIMARY KEY (realm, item, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS addon_latest (
  realm TEXT NOT NULL, item INTEGER NOT NULL, price INTEGER, day TEXT, uploaded TEXT,
  PRIMARY KEY (realm, item)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS addon_posts (
  item INTEGER NOT NULL, time INTEGER NOT NULL, price INTEGER NOT NULL, quantity INTEGER,
  PRIMARY KEY (item, time, price)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


# ---------- Lua SavedVariables reader ----------
TOKEN = re.compile(r"""
    (?P<ws>\s+|--\[(?P<eq>=*)\[.*?\](?P=eq)\]|--[^\n]*) |
    (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*') |
    (?P<num>-?(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)) |
    (?P<name>[A-Za-z_][A-Za-z0-9_]*) |
    (?P<sym>[{}\[\]=,;])
""", re.S | re.X)
ESC = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "\n": "\n", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _unquote(s: str) -> str:
    body = s[1:-1]
    if "\\" not in body:
        return body
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            n = body[i + 1]
            if n.isdigit():
                m = re.match(r"\d{1,3}", body[i + 1:])
                out.append(chr(int(m.group())))
                i += 1 + len(m.group())
                continue
            out.append(ESC.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def tokens(text: str):
    pos, n = 0, len(text)
    while pos < n:
        m = TOKEN.match(text, pos)
        if not m:
            raise ValueError(f"unexpected character {text[pos]!r} at {pos}")
        pos = m.end()
        if m.group("ws") is not None:
            continue
        kind = m.lastgroup
        if kind == "str":
            yield "v", _unquote(m.group())
        elif kind == "num":
            v = m.group()
            yield "v", int(v, 16) if v.lower().startswith(("0x", "-0x")) else (
                float(v) if any(c in v for c in ".eE") else int(v))
        elif kind == "name":
            v = m.group()
            if v in ("true", "false", "nil"):
                yield "v", {"true": True, "false": False, "nil": None}[v]
            else:
                yield "name", v
        elif kind == "sym":
            yield m.group(), None


def parse_saved_variables(text: str) -> dict:
    """Parse `NAME = value` assignments. Tables become dicts (array parts keyed 1, 2, ...)."""
    toks = list(tokens(text))
    i = 0

    def value():
        nonlocal i
        t, v = toks[i]
        if t == "v":
            i += 1
            return v
        if t == "{":
            return table()
        raise ValueError(f"unexpected token {t} {v!r}")

    def table():
        nonlocal i
        i += 1  # {
        out, n = {}, 1
        while toks[i][0] != "}":
            t, v = toks[i]
            if t == "[":
                i += 1
                k = value()
                assert toks[i][0] == "]", "expected ]"
                assert toks[i + 1][0] == "=", "expected ="
                i += 2
                out[k] = value()
            elif t == "name" and toks[i + 1][0] == "=":
                i += 2
                out[v] = value()
            else:
                out[n] = value()
                n += 1
            if toks[i][0] in (",", ";"):
                i += 1
        i += 1  # }
        return out

    result = {}
    while i < len(toks):
        t, v = toks[i]
        if t == "name" and toks[i + 1][0] == "=":
            i += 2
            result[v] = value()
        else:
            i += 1
    return result


# ---------- CBOR (what newer Auctionator versions serialize the price database with) ----------
def cbor_decode(buf: bytes):
    pos = 0

    def length(info: int) -> int:
        nonlocal pos
        if info < 24:
            return info
        n = {24: 1, 25: 2, 26: 4, 27: 8}[info]
        v = int.from_bytes(buf[pos:pos + n], "big")
        pos += n
        return v

    def item():
        nonlocal pos
        b = buf[pos]
        pos += 1
        major, info = b >> 5, b & 31
        if major == 0:
            return length(info)
        if major == 1:
            return -1 - length(info)
        if major in (2, 3):
            n = length(info)
            v = buf[pos:pos + n]
            pos += n
            return v.decode("latin-1") if major == 2 else v.decode("utf-8", "replace")
        if major == 4:
            return [item() for _ in range(length(info))]
        if major == 5:
            out = {}
            for _ in range(length(info)):
                k = item()
                out[k] = item()
            return out
        if major == 6:
            length(info)
            return item()
        if info == 20:
            return False
        if info == 21:
            return True
        if info in (22, 23):
            return None
        if info in (25, 26, 27):
            import struct
            n = {25: 2, 26: 4, 27: 8}[info]
            v = struct.unpack({2: ">e", 4: ">f", 8: ">d"}[n], buf[pos:pos + n])[0]
            pos += n
            return v
        raise ValueError(f"unsupported CBOR byte {b:#x} at {pos - 1}")

    return item()


# ---------- import ----------
def day_iso(d) -> str:
    return (DAY0 + timedelta(days=int(d))).isoformat()


def _days(t) -> dict:
    """Day tables come keyed by number (plain Lua) or by digit strings (CBOR)."""
    if not isinstance(t, dict):
        return {}
    return {int(k): v for k, v in t.items() if str(k).lstrip("-").isdigit()}


def item_id(key) -> int | None:
    k = str(key)
    return int(k) if k.isdigit() else None


def import_file(db: sqlite3.Connection, path: str, commit: str = "") -> dict:
    raw = open(path, "rb").read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    # latin-1 keeps every byte as one character, so CBOR strings inside survive the Lua parse.
    text = raw.decode("latin-1")
    sv = parse_saved_variables(text)
    db.executescript(SCHEMA)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stats = {"realms": {}, "posts": 0}
    prices = sv.get("AUCTIONATOR_PRICE_DATABASE") or {}
    daily, latest = [], []
    for realm, items in prices.items():
        if not isinstance(items, dict) or realm == "__dbversion":
            continue
        if items.get("serialized"):
            merged: dict = {}
            for k in sorted(x for x in items if isinstance(x, int)):
                part = cbor_decode(items[k].encode("latin-1"))
                if isinstance(part, dict):
                    merged.update(part)
            items = merged
        n = 0
        for key, d in items.items():
            item = item_id(key)
            if item is None or not isinstance(d, dict):
                continue
            hi, lo, av = (_days(d.get("h")), _days(d.get("l")), _days(d.get("a")))
            days = set(hi) | set(lo)
            for day in days:
                daily.append((realm, item, day_iso(day), lo.get(day) or hi.get(day), hi.get(day), av.get(day)))
            if d.get("m"):
                latest.append((realm, item, int(d["m"]), day_iso(max(days)) if days else None, now))
            n += 1
        stats["realms"][realm] = n
    posts = []
    for key, entries in (sv.get("AUCTIONATOR_POSTING_HISTORY") or {}).items():
        item = item_id(key)
        if item is None or not isinstance(entries, dict):
            continue
        for e in entries.values():
            if isinstance(e, dict) and e.get("time") and e.get("price"):
                posts.append((item, int(e["time"]), int(e["price"]), int(e.get("quantity") or 1)))
    stats["posts"] = len(posts)
    with db:
        db.executemany("INSERT OR REPLACE INTO addon_daily VALUES (?,?,?,?,?,?)", daily)
        db.executemany("INSERT OR REPLACE INTO addon_latest VALUES (?,?,?,?,?)", latest)
        db.executemany("INSERT OR REPLACE INTO addon_posts VALUES (?,?,?,?)", posts)
        if commit:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('addon_import', ?)", (f"{commit}:{IMPORT_VERSION}",))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('addon_import_at', ?)", (now,))
        try:
            watch = [int(x["id"]) for x in json.load(open(WATCHLIST, encoding="utf-8"))["items"]]
        except FileNotFoundError:
            watch = []
        cut = (datetime.now(timezone.utc).date() - timedelta(days=KEEP_DAYS)).isoformat()
        db.execute(f"DELETE FROM addon_daily WHERE day < ? AND item NOT IN ({','.join('?' * len(watch)) or 'NULL'})",
                   (cut, *watch))
    stats["days"] = len(daily)
    return stats


def main() -> int:
    if len(sys.argv) < 2 or not os.path.exists(sys.argv[1]):
        print("No Auctionator upload found.")
        return 0
    path, commit = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    done = db.execute("SELECT v FROM meta WHERE k = 'addon_import'").fetchone()
    if commit and done and done[0] == f"{commit}:{IMPORT_VERSION}":
        print(f"Auctionator upload {commit[:8]} already imported.")
        return 0
    stats = import_file(db, path, commit)
    open(os.path.join(os.path.dirname(DB_PATH) or ".", "addon_changed"), "w").close()
    print("Auctionator import: " + json.dumps(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
