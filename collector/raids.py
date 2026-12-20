"""Raid activity from Warcraft Logs, as a demand signal for raid consumables (flasks, elixirs, potions, herbs).

Raiders buy flasks and potions in the hours before they raid, and every raid that uploads a log to
Warcraft Logs is one group that just used them up. So the number of WoW Forever raid reports, by hour
and by day, tells us when demand peaks and whether it is growing.

Collect (every run, at most once per min_interval_minutes):
  - Warcraft Logs API v2 (GraphQL, free client credentials: secrets WCL_CLIENT_ID / WCL_CLIENT_SECRET,
    made at https://www.warcraftlogs.com/api/clients/). This is Warcraft Logs' official API, not scraping.
  - For each Forever raid zone (raids.json "zones", plus zones the API lists under a Forever expansion),
    list the public reports that started in the last rescan_hours (rescanned because many logs are
    uploaded after the raid), then walk back to backfill_from six hours at a time until history is full.
  - Only code, start, end and guild id are read: the cheapest query. It stops at max_pages_per_run or
    when this hour's API points pass max_points_share of the limit.
  - wcl_reports keeps raw reports raw_days; wcl_hourly (reports started per hour and zone) and
    wcl_daily (per US Eastern day: reports, guilds, raid hours) are rebuilt from them. wcl_daily is kept
    forever, wcl_hourly hourly_days.

Analyse (used by the dashboard and the Discord summary):
  - When people raid: average reports started for each hour of the week (US Eastern), last 28 days.
  - What prices do around it: each group's price against its own 7-day median for each hour of the
    week, the cheapest and priciest 3-hour windows, how much pricier the 6 hours before raids are than
    the 6 hours after, and the lag at which raid counts and prices line up best.
  - Daily model: does the price run-up from noon to noon go with how many raids start that evening?
    Least squares on our own days, used for the 7-day forecast only once it is clearly there.
  - Next 7 days: expected raids per day from the same weekday over the last 3 weeks and the trend.
  - Surge: reports in the last 24h (ending 3h ago, so late uploads are mostly in) against the same
    window 7 and 14 days before. A surge alert goes to Discord (cooldown surge_cooldown_hours).

Writes data/raids_changed when new reports were stored. Without the secrets it does nothing.
Run directly for a text report: python3 collector/raids.py --report [data/ah.sqlite]

Env: AH_DB, WCL_CLIENT_ID, WCL_CLIENT_SECRET, DISCORD_WEBHOOK_URL (optional), RAIDS_FORCE=1 (ignore the interval).
     The surge alert only goes to Discord with DISCORD_SCOPE=all (default is watchlist-only).
"""

from __future__ import annotations

import base64
import bisect
import json
import os
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
ET = ZoneInfo("America/New_York")
UA = "wow-forever-ah-scan/1.0 (personal, non-commercial)"
DASH = os.environ.get("DASHBOARD_URL", "https://wow-ah-dashboard.pages.dev").rstrip("/")
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
GROUP_PLURAL = {"Herb": "Herbs", "Flask": "Flasks", "Elixir": "Elixirs", "Potion": "Potions"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS wcl_reports (
  code TEXT PRIMARY KEY, zone INTEGER, start INTEGER, end INTEGER, guild INTEGER, seen INTEGER
);
CREATE INDEX IF NOT EXISTS wcl_reports_start ON wcl_reports(start);
CREATE TABLE IF NOT EXISTS wcl_hourly (hour INTEGER, zone INTEGER, n INTEGER, PRIMARY KEY (hour, zone)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS wcl_daily (
  day TEXT, zone INTEGER, n INTEGER, guilds INTEGER, raid_hours REAL, PRIMARY KEY (day, zone)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS wcl_zones (zone INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS wcl_state (k TEXT PRIMARY KEY, v TEXT);
"""

REPORTS_Q = """
query R($z: Int, $s: Float, $e: Float, $p: Int) {
  reportData { reports(zoneID: $z, startTime: $s, endTime: $e, limit: 100, page: $p) {
    has_more_pages data { code startTime endTime guild { id } } } }
  rateLimitData { limitPerHour pointsSpentThisHour }
}"""
ZONES_Q = "{ worldData { expansions { id name zones { id name } } } }"


def cfg() -> dict:
    return json.load(open(os.path.join(ROOT, "raids.json"), encoding="utf-8"))


def iso_ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def et_day(t: float) -> str:
    return datetime.fromtimestamp(t, ET).date().isoformat()


def how(t: float) -> int:
    """Hour of the week in US Eastern time, 0 = Monday 00:00."""
    d = datetime.fromtimestamp(t, ET)
    return d.weekday() * 24 + d.hour


def how_label(k: int) -> str:
    h = k % 24
    return f"{DAYS[k // 24]} {(h % 12) or 12} {'AM' if h < 12 else 'PM'}"


def state(db: sqlite3.Connection, k: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT v FROM wcl_state WHERE k = ?", (k,)).fetchone()
    return row[0] if row else default


def set_state(db: sqlite3.Connection, k: str, v) -> None:
    db.execute("INSERT OR REPLACE INTO wcl_state VALUES (?, ?)", (k, str(v)))


# ---------------- collect ----------------
class Api:
    """Tries each (API address, token address) pair in raids.json "endpoints" until one answers, then sticks to it."""

    def __init__(self, c: dict, cid: str, secret: str):
        self.c = c
        self.auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        self.tokens: dict[str, str] = {}
        self.ep: tuple[str, str] | None = None
        self.url = None
        self.limit = self.spent = None
        self.calls = 0
        self.deadline = time.time() + c.get("time_budget_s", 150)

    def token(self, token_url: str) -> str:
        if token_url not in self.tokens:
            body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
            req = urllib.request.Request(token_url, data=body, method="POST",
                                         headers={"Authorization": f"Basic {self.auth}", "User-Agent": UA})
            self.tokens[token_url] = json.load(urllib.request.urlopen(req, timeout=30))["access_token"]
        return self.tokens[token_url]

    def _post(self, url: str, token: str, query: str, variables: dict | None) -> dict:
        req = urllib.request.Request(url, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                     method="POST", headers={"Authorization": f"Bearer {token}",
                                                             "Content-Type": "application/json", "User-Agent": UA})
        for attempt in range(3):
            try:
                return json.load(urllib.request.urlopen(req, timeout=40))
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                if attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("unreachable")

    def select(self, zones: dict[str, str]) -> list[dict] | None:
        """Find the endpoint that serves WoW Forever: its zone list must have a Forever expansion, or one of the
        raids.json zones with the same id and name. Retail (www) also answers, with other zones under the same ids,
        so answering is not enough. Returns that endpoint's expansions, or None (with what each one said)."""
        want = {int(k): v.lower() for k, v in zones.items()}
        for url, token_url in [tuple(e) for e in self.c["endpoints"]]:
            try:
                tok = self.token(token_url)
            except (urllib.error.HTTPError, urllib.error.URLError) as e:
                print(f"raids: token from {token_url} refused ({getattr(e, 'code', '')} {getattr(e, 'reason', '')})")
                continue
            try:
                out = self._post(url, tok, ZONES_Q, None)
            except urllib.error.HTTPError as e:
                body = e.read()[:200].decode("utf-8", "replace") if e.fp else ""
                print(f"raids: {url} (token from {token_url}) answered {e.code} {body!r}")
                if "opted into" in body:
                    print("raids: ACTION NEEDED: sign in at https://forever.warcraftlogs.com/profile and opt the API "
                          "client into the new API rate limits. Until then nothing is collected.")
                continue
            except urllib.error.URLError as e:
                print(f"raids: {url} unreachable ({e.reason})")
                continue
            self.calls += 1
            exps = ((out.get("data") or {}).get("worldData") or {}).get("expansions") or []
            names = "; ".join(f"{x['id']} {x['name']} ({len(x.get('zones') or [])} zones)" for x in exps)
            forever = any("forever" in (x.get("name") or "").lower() for x in exps)
            match = [z for x in exps for z in x.get("zones") or [] if want.get(z["id"]) == (z.get("name") or "").lower()]
            if forever or match:
                print(f"raids: using {url} (token from {token_url}); expansions: {names}")
                self.ep, self.url = (url, token_url), url
                return exps
            print(f"raids: {url} has no WoW Forever zones, skipping it; expansions: {names or out.get('errors')}")
        return None

    def q(self, query: str, variables: dict | None = None) -> dict:
        url, token_url = self.ep
        out = self._post(url, self.token(token_url), query, variables)
        self.calls += 1
        if out.get("errors"):
            raise RuntimeError(f"GraphQL error: {json.dumps(out['errors'])[:400]}")
        rl = (out.get("data") or {}).get("rateLimitData")
        if rl:
            self.limit, self.spent = rl["limitPerHour"], rl["pointsSpentThisHour"]
        return out["data"]

    def over_budget(self) -> bool:
        return bool(self.limit and self.spent is not None and self.spent >= self.limit * self.c["max_points_share"])


def discover_zones(db: sqlite3.Connection, exps: list[dict], c: dict) -> None:
    """Add zones of any Forever expansion (new raids open in phases) to the raids.json zones."""
    for z, name in c["zones"].items():
        db.execute("INSERT OR IGNORE INTO wcl_zones VALUES (?, ?)", (int(z), name))
    if not c.get("auto_zones"):
        return
    known = {r[0] for r in db.execute("SELECT zone FROM wcl_zones")}
    skip = set(c.get("exclude_zones", []))
    for x in exps:
        if "forever" not in (x.get("name") or "").lower():
            continue
        print(f"raids: {x['name']} zones: " + "; ".join(f"{z['id']} {z['name']}" for z in x.get("zones") or []))
        for z in x.get("zones") or []:
            if z["id"] in skip or "dungeon" in (z.get("name") or "").lower():
                continue
            if z["id"] not in known:
                print(f"raids: new Forever zone {z['id']} {z['name']}")
            db.execute("INSERT OR REPLACE INTO wcl_zones VALUES (?, ?)", (z["id"], z["name"]))


MAX_PAGE = 25  # Warcraft Logs refuses page 26+ ("until the performance of paginated queries can be improved")


def fetch_window(db: sqlite3.Connection, api: Api, zone: int, t0: float, t1: float, pages: list[int]) -> bool | None:
    """Store every report of `zone` that started in [t0, t1). True when complete, None when the budget ran out.
    A window with more than 25 pages (2,500 reports) is split in half and each half fetched on its own."""
    page, now = 1, int(time.time())
    while True:
        if pages[0] <= 0 or api.over_budget() or time.time() > api.deadline:
            return None
        r = api.q(REPORTS_Q, {"z": zone, "s": t0 * 1000, "e": t1 * 1000, "p": page})["reportData"]["reports"]
        pages[0] -= 1
        for x in r.get("data") or []:
            db.execute("INSERT INTO wcl_reports VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(code) DO UPDATE SET "
                       "end = excluded.end, guild = excluded.guild",
                       (x["code"], zone, int(x["startTime"] // 1000), int((x.get("endTime") or x["startTime"]) // 1000),
                        (x.get("guild") or {}).get("id"), now))
        if not r.get("has_more_pages"):
            return True
        if page >= MAX_PAGE and t1 - t0 > 600:
            mid = (t0 + t1) / 2
            first = fetch_window(db, api, zone, t0, mid, pages)
            return fetch_window(db, api, zone, mid, t1, pages) if first else first
        if page >= MAX_PAGE:
            print(f"raids: over 2,500 reports in 10 minutes in zone {zone}; some were skipped")
            return True
        page += 1


def rebuild(db: sqlite3.Connection, c: dict) -> None:
    """Hourly and daily counts from raw reports. Only periods the raw table fully covers are rebuilt."""
    now = time.time()
    cutoff = now - c["raw_days"] * 86400
    db.execute("DELETE FROM wcl_reports WHERE start < ?", (cutoff,))
    first = db.execute("SELECT MIN(start) FROM wcl_reports").fetchone()[0]
    if first is None:
        return
    # Raw data is complete from the later of the backfill point and the retention cutoff.
    back = float(state(db, "back", str(now)))
    full_from = max(back, cutoff + 86400)
    h0 = int(full_from // 3600 + 1) * 3600
    db.execute("DELETE FROM wcl_hourly WHERE hour >= ?", (h0,))
    db.execute("INSERT INTO wcl_hourly SELECT start / 3600 * 3600 AS h, zone, COUNT(*) FROM wcl_reports "
               "WHERE start >= ? GROUP BY h, zone", (h0,))
    db.execute("DELETE FROM wcl_hourly WHERE hour < ?", (now - c["hourly_days"] * 86400,))
    d0 = (datetime.fromtimestamp(full_from, ET).date() + timedelta(days=1))
    t0 = datetime(d0.year, d0.month, d0.day, tzinfo=ET).timestamp()
    agg: dict[tuple[str, int], list] = {}
    for zone, start, end, guild in db.execute("SELECT zone, start, end, guild FROM wcl_reports WHERE start >= ?", (t0,)):
        a = agg.setdefault((et_day(start), zone), [0, set(), 0.0])
        a[0] += 1
        if guild:
            a[1].add(guild)
        a[2] += max(0, min(end - start, 8 * 3600)) / 3600
    db.execute("DELETE FROM wcl_daily WHERE day >= ?", (d0.isoformat(),))
    db.executemany("INSERT INTO wcl_daily VALUES (?, ?, ?, ?, ?)",
                   [(d, z, a[0], len(a[1]), round(a[2], 1)) for (d, z), a in agg.items()])


def collect(db: sqlite3.Connection) -> int:
    c = cfg()
    cid, secret = os.environ.get("WCL_CLIENT_ID", ""), os.environ.get("WCL_CLIENT_SECRET", "")
    if not (cid and secret):
        print("raids: WCL_CLIENT_ID / WCL_CLIENT_SECRET not set, skipping Warcraft Logs.")
        return 0
    # Schema 3: early live runs stored retail reports (www) and an incomplete scan, so start clean once.
    if state(db, "schema") != "3":
        for t in ("wcl_reports", "wcl_hourly", "wcl_daily", "wcl_zones"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM wcl_state")
        set_state(db, "schema", "3")
        db.commit()
        open(os.path.join(os.path.dirname(os.environ.get("AH_DB", "data/ah.sqlite")) or ".", "raids_changed"), "w").close()
    now = time.time()
    if os.environ.get("RAIDS_FORCE") != "1" and now - float(state(db, "last_run", "0")) < c["min_interval_minutes"] * 60:
        print("raids: ran less than an hour ago, skipping.")
        return 0
    api = Api(c, cid, secret)
    exps = api.select(c["zones"])
    if exps is None:
        print("raids: WARNING no Warcraft Logs address serves WoW Forever zones; nothing collected. "
              "See the lines above for what each address answered.")
        set_state(db, "last_run", int(now))
        db.commit()
        return 0
    discover_zones(db, exps, c)
    zones = [r[0] for r in db.execute("SELECT zone FROM wcl_zones ORDER BY zone")]
    before = db.execute("SELECT COUNT(*) FROM wcl_reports").fetchone()[0]
    pages = [c["max_pages_per_run"]]
    # Recent: the last rescan_hours (late uploads), reaching back to the last complete scan after an outage.
    t_recent = now - c["rescan_hours"] * 3600
    front = float(state(db, "front", str(t_recent)))
    t_from = max(min(t_recent, front - 3600), now - 3 * 86400)
    done = all([fetch_window(db, api, z, t_from, now + 3600, pages) for z in zones])
    if done:
        set_state(db, "front", int(now))
        if state(db, "back") is None:
            set_state(db, "back", int(t_from))
        db.commit()
    # Backfill six hours at a time, newest first, saving progress after each block, while there is budget.
    start = iso_ts(c["backfill_from"])
    while done and float(state(db, "back", str(now))) > start:
        b = float(state(db, "back"))
        a = max(start, b - 6 * 3600)
        if not all([fetch_window(db, api, z, a, b, pages) for z in zones]):
            break
        set_state(db, "back", int(a))
        db.commit()
    rebuild(db, c)
    set_state(db, "last_run", int(now))
    if api.url:
        set_state(db, "api_url", api.url)
    db.commit()
    new = db.execute("SELECT COUNT(*) FROM wcl_reports").fetchone()[0] - before
    back = float(state(db, "back", str(now)))
    print(f"raids: {api.calls} API calls via {api.url}, {new} new reports, {len(zones)} zones; "
          f"points {api.spent}/{api.limit} this hour; history from "
          f"{datetime.fromtimestamp(back, timezone.utc):%Y-%m-%d %H:%M} UTC"
          + ("" if back <= start else " (still backfilling)"))
    if not db.execute("SELECT 1 FROM wcl_reports LIMIT 1").fetchone():
        print("raids: WARNING no reports found for any zone. Check the zone ids in raids.json and the API address.")
    if not done:
        print("raids: stopped at the page/points budget; the next run continues.")
    return new


# ---------------- analyse ----------------
def _group_index(db: sqlite3.Connection, groups: list[str], t0: int, t1: int) -> dict[str, dict[int, float]]:
    """Each group's price, hour by hour: median over its items of (price / item's trailing 7-day median - 1), in %."""
    try:
        wl = json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]
    except FileNotFoundError:
        return {}
    members = {g: [x["id"] for x in wl if x["group"] == g] for g in groups}
    ids = [i for m in members.values() for i in m]
    if not ids or not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'watch_hourly'").fetchone():
        return {}
    series: dict[int, tuple[list[float], list[int]]] = {}
    marks = ",".join("?" * len(ids))
    for item, snap, p in db.execute(f"SELECT item, snapshot, price FROM watch_hourly WHERE item IN ({marks}) "
                                    "AND price > 0 ORDER BY item, snapshot", ids):
        s = series.setdefault(item, ([], []))
        s[0].append(iso_ts(snap))
        s[1].append(p)
    dev: dict[int, dict[int, float]] = {}
    for item, (ts, ps) in series.items():
        out = dev.setdefault(item, {})
        for h in range(t0, t1, 3600):
            j = bisect.bisect_right(ts, h + 3599) - 1  # latest price within this hour or before
            if j < 0 or h - ts[j] > 3 * 3600:
                continue
            k = bisect.bisect_left(ts, h - 7 * 86400)
            window = ps[k:j]
            if len(window) >= 48:
                out[h] = 100.0 * (ps[j] / statistics.median(window) - 1)
    res = {}
    for g, m in members.items():
        idx = {}
        for h in range(t0, t1, 3600):
            vs = [dev[i][h] for i in m if h in dev.get(i, {})]
            if vs and len(vs) >= max(1, len(m) // 2):
                idx[h] = statistics.median(vs)
        res[g] = idx
    return res


def _corr(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sx = sum((x - mx) ** 2 for x in xs) ** 0.5
    sy = sum((y - my) ** 2 for y in ys) ** 0.5
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx and sy else None


def _block(prof: list[float | None], width: int, best) -> int | None:
    """Start hour-of-week of the `width`-hour block (wrapping) with the best mean."""
    scores = []
    for k in range(168):
        vs = [prof[(k + i) % 168] for i in range(width)]
        if all(v is not None for v in vs):
            scores.append((statistics.fmean(vs), k))
    return best(scores)[1] if scores else None


def analyze(db: sqlite3.Connection, now: float | None = None) -> dict | None:
    db.executescript(SCHEMA)
    c = cfg()
    now = now or time.time()
    hourly: dict[int, int] = {}
    for h, n in db.execute("SELECT hour, SUM(n) FROM wcl_hourly GROUP BY hour"):
        hourly[h] = n
    if not hourly:
        return None
    zones = dict(db.execute("SELECT zone, name FROM wcl_zones"))
    back = float(state(db, "back", str(min(hourly))))
    first_h = int(max(back, min(hourly)) // 3600 + 1) * 3600
    last_h = int(now // 3600) * 3600
    hours = list(range(first_h, last_h, 3600))
    count = lambda h: hourly.get(h, 0)  # noqa: E731  (hours inside the covered range with no report are 0)

    # When people raid: hour-of-week averages over the last 28 days.
    from28 = max(first_h, last_h - 28 * 86400)
    sums, ns = [0.0] * 168, [0] * 168
    for h in range(from28, last_h - 3 * 3600, 3600):
        k = how(h)
        sums[k] += count(h)
        ns[k] += 1
    raid_how = [round(sums[k] / ns[k], 2) if ns[k] else None for k in range(168)]
    ranked = sorted((v, k) for k, v in enumerate(raid_how) if v)
    peaks = []
    for v, k in reversed(ranked):
        if all(min((k - p) % 168, (p - k) % 168) > 3 for p in peaks):
            peaks.append(k)
        if len(peaks) == 4:
            break

    # Daily totals per US Eastern day.
    daily: dict[str, dict] = {}
    for day, zone, n, guilds, rh in db.execute("SELECT day, zone, n, guilds, raid_hours FROM wcl_daily ORDER BY day"):
        d = daily.setdefault(day, {"n": 0, "g": 0, "rh": 0.0, "z": {}})
        d["n"] += n
        d["g"] += guilds
        d["rh"] += rh
        zn = zones.get(zone, str(zone))
        d["z"][zn] = d["z"].get(zn, 0) + n
    today = et_day(now)
    complete = [d for d in sorted(daily) if d < today]
    tot = {d: daily[d]["n"] for d in complete}
    l7, p7 = complete[-7:], complete[-14:-7]
    trend = (sum(tot[d] for d in l7) / sum(tot[d] for d in p7) - 1) * 100 if len(p7) == 7 and sum(tot[d] for d in p7) else None

    # Prices around raids.
    groups = c["groups"]
    gidx = _group_index(db, groups, max(first_h - 86400, last_h - 61 * 86400), last_h)
    gout = {}
    w = [v or 0.0 for v in raid_how]
    wsum = sum(w)
    for g in groups:
        idx = gidx.get(g, {})
        ps, pn = [0.0] * 168, [0] * 168
        for h, v in idx.items():
            if h < from28:
                continue
            k = how(h)
            ps[k] += v
            pn[k] += 1
        prof = [round(ps[k] / pn[k], 2) if pn[k] else None for k in range(168)]
        if sum(1 for v in prof if v is not None) < 140:  # about 6 days of prices since raids began
            gout[g] = {"n_hours": len(idx), "prof": prof}
            continue
        # How much pricier the 6h before a raid hour are than the 6h after, weighted by raids in that hour.
        pre = 0.0
        if wsum:
            for k in range(168):
                b = [prof[(k - i) % 168] for i in range(1, 7)]
                a = [prof[(k + i) % 168] for i in range(1, 7)]
                b, a = [x for x in b if x is not None], [x for x in a if x is not None]
                if b and a:
                    pre += w[k] * (statistics.fmean(b) - statistics.fmean(a))
            pre /= wsum
        # Lag where raid counts and prices line up best (negative: prices lead raids).
        rs = {h: (count(h - 3600) + count(h) + count(h + 3600)) / 3 for h in hours}
        best = None
        for lag in range(-36, 13):
            pairs = [(rs[h], idx[h + lag * 3600]) for h in hours if h in rs and h + lag * 3600 in idx]
            if len(pairs) >= 120:
                r = _corr([p[0] for p in pairs], [p[1] for p in pairs])
                if r is not None and (best is None or r > best[1]):
                    best = (lag, r, len(pairs))
        gout[g] = {"n_hours": len(idx), "days": round(sum(pn) / 24, 1), "prof": prof, "buy": _block(prof, 3, min), "sell": _block(prof, 3, max),
                   "pre": round(pre, 1), "lag": best[0] if best else None, "r": round(best[1], 2) if best else None}
        if gout[g]["buy"] is not None:
            gout[g]["buy_v"] = round(statistics.fmean(prof[(gout[g]["buy"] + i) % 168] for i in range(3)), 1)
            gout[g]["sell_v"] = round(statistics.fmean(prof[(gout[g]["sell"] + i) % 168] for i in range(3)), 1)

    # Daily model: noon-to-noon price change (ET) against raids that evening, from all days we have.
    for g in groups:
        idx = gidx.get(g, {})
        xs, ys = [], []
        for d in complete[-60:]:
            dd = datetime.fromisoformat(d).replace(tzinfo=ET)
            t1 = int(dd.replace(hour=12).timestamp()) // 3600 * 3600
            t0 = t1 - 86400
            near = [tot[x] for x in complete if abs((datetime.fromisoformat(x) - dd.replace(tzinfo=None)).days) <= 14]
            if t0 in idx and t1 in idx and len(near) >= 5 and statistics.fmean(near):
                xs.append(tot[d] / statistics.fmean(near) - 1)
                ys.append(idx[t1] - idx[t0])
        r = _corr(xs, ys)
        beta = None
        if r is not None:
            mx = statistics.fmean(xs)
            vx = sum((x - mx) ** 2 for x in xs)
            beta = sum((x - mx) * (y - statistics.fmean(ys)) for x, y in zip(xs, ys)) / vx if vx else None
        level = ("Medium" if len(xs) >= 14 and r is not None and abs(r) >= 0.5 else
                 "Low" if len(xs) >= 10 and r is not None and abs(r) >= 0.3 else None)
        gout.setdefault(g, {})["daily"] = {"n": len(xs), "r": None if r is None else round(r, 2),
                                          "beta": None if beta is None else round(beta, 1), "level": level}

    # Next 7 days.
    fc = []
    base = statistics.fmean([tot[d] for d in complete[-14:]]) if len(complete) >= 5 else None
    tmul = min(1.3, max(0.7, 1 + trend / 100)) if trend is not None else 1.0
    for i in range(0, 7):
        day = (datetime.fromtimestamp(now, ET).date() + timedelta(days=i))
        same = [tot[d] for d in complete[-21:] if datetime.fromisoformat(d).weekday() == day.weekday()]
        if not same or not base:
            continue
        exp = statistics.fmean(same) * tmul
        row = {"day": day.isoformat(), "exp": round(exp), "vs": round((exp / base - 1) * 100), "g": {}}
        if i == 0:
            row["so_far"] = daily.get(today, {}).get("n", 0)
        for g in groups:
            dm = gout.get(g, {}).get("daily") or {}
            if dm.get("level") and dm.get("beta") is not None:
                row["g"][g] = round(dm["beta"] * (exp / base - 1), 1)
        fc.append(row)

    # Surge: last 24h (ending 3h ago) against the same window 7 and 14 days before.
    end = last_h - 3 * 3600
    win = lambda e: sum(count(h) for h in range(e - 86400, e, 3600))  # noqa: E731
    ref = [win(end - k * 7 * 86400) for k in (1, 2) if end - k * 7 * 86400 - 86400 >= first_h]
    surge = None
    if ref and statistics.fmean(ref):
        cur = win(end)
        surge = {"n": cur, "ref": round(statistics.fmean(ref)), "ratio": round(cur / statistics.fmean(ref), 2),
                 "weeks": len(ref)}

    return {
        "built": int(now), "from": first_h, "zones": zones, "api_url": state(db, "api_url"),
        "last_run": int(float(state(db, "last_run", "0"))), "backfilling": back > iso_ts(c["backfill_from"]) + 3600,
        "daily": [[d, daily[d]["n"], daily[d]["g"], round(daily[d]["rh"]), daily[d]["z"]] for d in sorted(daily)[-60:]],
        "how": raid_how, "peaks": peaks, "trend": None if trend is None else round(trend),
        "base": None if base is None else round(base), "groups": gout, "forecast": fc, "surge": surge,
    }


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.0f}%"


def group_line(g: str, x: dict) -> str | None:
    if x.get("buy") is None:
        return None
    s = (f"{GROUP_PLURAL.get(g, g)}: cheapest {how_label(x['buy'])}-{how_label((x['buy'] + 3) % 168).split(' ', 1)[1]} "
         f"({pct(x['buy_v'])} vs 7-day median), priciest {how_label(x['sell'])}-"
         f"{how_label((x['sell'] + 3) % 168).split(' ', 1)[1]} ({pct(x['sell_v'])}), from {x['days']:.0f} days.")
    if x.get("pre"):
        s += f" The 6h before raids run {abs(x['pre']):.1f}% {'pricier' if x['pre'] > 0 else 'cheaper'} than the 6h after."
    return s


def summary_lines(db: sqlite3.Connection) -> list[str]:
    """Plain-text block for the Discord daily summary."""
    a = analyze(db)
    if not a or not a["daily"]:
        return []
    lines = []
    y = [d for d in a["daily"] if d[0] < et_day(time.time())]
    if y:
        d = y[-1]
        lines.append(f"Yesterday: **{d[1]:,} raid logs** from {d[2]:,} guilds"
                     + (f" (14-day average {a['base']:,})" if a["base"] else "")
                     + (f". Last 7 days {pct(a['trend'])} vs the week before." if a["trend"] is not None else "."))
    if a["peaks"]:
        lines.append("Raid peaks (ET): " + ", ".join(f"{how_label(k)} ({a['how'][k]:.0f}/h)" for k in a["peaks"][:3]) + ".")
    for g, x in a["groups"].items():
        s = group_line(g, x)
        if s:
            lines.append(s)
    for f in a["forecast"][:4]:
        day = datetime.fromisoformat(f["day"]).strftime("%a")
        gl = ", ".join(f"{GROUP_PLURAL.get(g, g)} {pct(v)}" for g, v in f["g"].items())
        lines.append(f"{day}: about {f['exp']:,} raids ({pct(f['vs'])} vs average)" + (f" ➜ noon-to-noon {gl}" if gl else ""))
    if a["backfilling"]:
        lines.append("_Still loading raid history from Warcraft Logs._")
    return lines


def surge_alert(db: sqlite3.Connection) -> None:
    hook = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if os.environ.get("DISCORD_SCOPE", "watchlist").strip().lower() != "all":
        return  # watchlist-only Discord: raid timing goes in the daily watchlist report instead
    a = analyze(db)
    if not hook or not a or not a["surge"]:
        return
    c, s = cfg(), a["surge"]
    if s["ratio"] < c["surge_ratio"] or s["n"] < c["surge_min_reports"]:
        return
    if time.time() - float(state(db, "surge_alerted", "0")) < c["surge_cooldown_hours"] * 3600:
        return
    lines = [f"**{s['n']:,} raid logs** in the 24h to 3 hours ago, {s['ratio']:.1f}x the same window "
             f"{'last week' if s['weeks'] == 1 else 'the last two weeks'} ({s['ref']:,}). More raiders means more "
             "flasks, elixirs and potions bought: watch for prices rising and thinner stock."]
    lines += [s for g, x in a["groups"].items() if (s := group_line(g, x))]
    payload = {"username": "AH Raid Watch", "allowed_mentions": {"parse": []},
               "embeds": [{"title": "⚔️ Raid activity surge (Warcraft Logs)", "description": "\n".join(lines)[:4000],
                           "url": DASH, "color": 0xD9A441}]}
    req = urllib.request.Request(hook, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "DiscordBot (personal-ah-scanner, 1.0)"})
    try:
        urllib.request.urlopen(req, timeout=30).read()
        set_state(db, "surge_alerted", int(time.time()))
        db.commit()
        print("raids: sent surge alert")
    except urllib.error.HTTPError as e:
        print(f"raids: Discord error {e.code}", file=sys.stderr)


def report(db: sqlite3.Connection) -> None:
    a = analyze(db)
    if not a:
        print("No raid data yet.")
        return
    print(f"Raid data from {datetime.fromtimestamp(a['from'], timezone.utc):%Y-%m-%d %H:%M} UTC, zones {a['zones']}")
    for d in a["daily"][-14:]:
        print(f"  {d[0]}  {d[1]:5} reports  {d[2]:4} guilds  {d[4]}")
    print("Trend (7d vs prior 7d):", pct(a["trend"]))
    print("Peaks (ET):", [how_label(k) for k in a["peaks"]])
    for g, x in a["groups"].items():
        print(f"{g}: {group_line(g, x) or 'not enough price hours yet'}  lag {x.get('lag')}h r={x.get('r')}  "
              f"daily {x.get('daily')}")
    for f in a["forecast"]:
        print("  forecast", f)
    print("Surge:", a["surge"])


def main() -> int:
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    db = sqlite3.connect(args[0] if args else os.environ.get("AH_DB", "data/ah.sqlite"))
    db.executescript(SCHEMA)
    if "--report" in sys.argv:
        report(db)
        return 0
    new = collect(db)
    if new:
        open(os.path.join(os.path.dirname(os.environ.get("AH_DB", "data/ah.sqlite")) or ".", "raids_changed"), "w").close()
        surge_alert(db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
