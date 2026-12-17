"""Fill in names and categories for items missing from dashboard/names.json.

The bundled list covers Classic items only, so new WoW Forever items show up as
"Item 249274". This looks them up in Blizzard's static-forever item data (same Battle.net
keys as blizzard.py) and caches the results in data/names_extra.json, which travels with
the data branch. Only unknown items are fetched, at most MAX_LOOKUPS per run.

Env: BNET_CLIENT_ID, BNET_CLIENT_SECRET, BNET_REGION (us), AH_DB, MAX_LOOKUPS (600)
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import blizzard  # noqa: E402  (reuses token + request helpers)

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("AH_DB", "data/ah.sqlite")
EXTRA = os.path.join(os.path.dirname(DB_PATH) or ".", "names_extra.json")
MAX_LOOKUPS = int(os.environ.get("MAX_LOOKUPS", "600"))
QUALITY = {"POOR": 0, "COMMON": 1, "UNCOMMON": 2, "RARE": 3, "EPIC": 4, "LEGENDARY": 5, "ARTIFACT": 6, "HEIRLOOM": 7}


def main() -> int:
    cid, secret = os.environ.get("BNET_CLIENT_ID"), os.environ.get("BNET_CLIENT_SECRET")
    if not cid or not secret:
        print("BNET credentials not set, skipping item names")
        return 0
    base = json.load(open(os.path.join(HERE, "..", "dashboard", "names.json"), encoding="utf-8"))
    extra = json.load(open(EXTRA, encoding="utf-8")) if os.path.exists(EXTRA) else {}
    db = sqlite3.connect(DB_PATH)
    seen = {r[0] for r in db.execute("SELECT DISTINCT item FROM prices")}
    if db.execute("SELECT name FROM sqlite_master WHERE name = 'bz_items'").fetchone():
        seen |= {r[0] for r in db.execute("SELECT DISTINCT item FROM bz_items")}
    missing = sorted(i for i in seen if str(i) not in base and str(i) not in extra)
    if not missing:
        print("item names: nothing missing")
        return 0
    tok = blizzard.token(cid, secret)
    found = failed = 0
    namespace = f"static-forever-{blizzard.REGION}"  # item data lives in the static namespace

    def lookup(item: int):
        try:
            return item, get_static(f"/data/wow/item/{item}", tok, namespace), None
        except urllib.error.HTTPError as e:
            return item, None, e.code
        except Exception as e:  # network hiccup: try again next run
            return item, None, str(e)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        for item, data, err in pool.map(lookup, missing[:MAX_LOOKUPS]):
            if data is not None:
                extra[str(item)] = [
                    data.get("name") or f"Item {item}",
                    QUALITY.get((data.get("quality") or {}).get("type", ""), 1),
                    (data.get("item_class") or {}).get("name") or "",
                    (data.get("item_subclass") or {}).get("name") or "",
                ]
                found += 1
            else:
                failed += 1
                if err == 404:
                    extra[str(item)] = None  # unknown to Blizzard too; don't ask again
    with open(EXTRA, "w", encoding="utf-8") as f:
        json.dump(extra, f, separators=(",", ":"), ensure_ascii=False)
    left = max(len(missing) - MAX_LOOKUPS, 0)
    print(f"item names: added {found}, failed {failed}, {left} still to look up")
    if found:
        open(os.path.join(os.path.dirname(DB_PATH) or ".", "changed"), "w").close()
    return 0


def get_static(path: str, tok: str, namespace: str) -> dict:
    import gzip
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({"namespace": namespace, "locale": "en_US"})
    req = urllib.request.Request(
        f"https://{blizzard.REGION}.api.blizzard.com{path}?{q}",
        headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return json.loads(body)


if __name__ == "__main__":
    sys.exit(main())
