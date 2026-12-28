"""Forecast how WoW Forever news moves herb, flask and elixir prices.

How it works (an "event study" on our own price history):
  1. Each article in news_posts is matched to kinds of news (news_impact.json "events"): more herbs,
     cheaper recipes, raid nerfs, ban waves... Articles that land within cluster_hours of each other
     form one news burst, because their price effects can't be told apart.
  2. For every past burst we measure what each watchlist group (median of its items) and each item
     did 6h, 24h and 72h after the first article, from watch_hourly.
  3. A new article's forecast for each group blends the measured moves after the same kind of news
     with an anchor taken from this game's own price history: news_impact.json says only which way a
     group moves and how hard (weak / medium / strong), and the size is the 25th / 50th / 90th
     percentile 24h move that group has really made. WoW prices swing far more than
     traditional markets, so the anchor follows them. It counts as prior_weight examples, so measured
     moves after real news take over quickly. A burst that is still under way counts as soon as half
     the horizon has passed (provisional). Speculation and announced-but-not-live changes are scaled
     down, and speculation is never learned from.
  4. Confidence (0-100, Low/Medium/High) grows with the number of past examples, how often they moved
     the same way, the size of the move compared with normal hourly noise, and whether Blizzard made
     it official. Risk (Low/Medium/High) comes from how jumpy the group normally is, how much past
     outcomes disagreed and how thin the market is.
  5. Every forecast is stored in impact_forecasts and graded once its 24h/72h point has passed, so
     the track record shows how often each confidence level was right. Articles that were already
     stored when forecasting started get a "backtest" forecast that leaves their own burst out.

Used by collector/news.py (Discord forecast on new articles) and dashboard/build.py (data/impact.json).
Run directly for a text report: python3 collector/impact.py [data/ah.sqlite]
"""

from __future__ import annotations

import bisect
import json
import os
import re
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")

SCHEMA = """
CREATE TABLE IF NOT EXISTS impact_forecasts (
  article TEXT, grp TEXT, horizon INTEGER, made_at INTEGER, t0 INTEGER, pred REAL, conf TEXT, score INTEGER,
  actual REAL, backtest INTEGER, PRIMARY KEY (article, grp, horizon)
);
CREATE TABLE IF NOT EXISTS impact_meta (k TEXT PRIMARY KEY, v TEXT);
"""
# Bump when the forecasting method changes: backtest forecasts are then redone with the new method.
# Live forecasts are kept as they were made, so the live track record stays honest.
MODEL = "3"
GROUP_ORDER = ["Herb", "Flask", "Elixir", "Potion", "Vial", "Reagent", "Enchanting mat", "Darkmoon card"]
GROUP_PLURAL = {"Herb": "Herbs", "Flask": "Flasks", "Elixir": "Elixirs", "Potion": "Potions", "Vial": "Vials",
                "Reagent": "Reagents", "Enchanting mat": "Enchanting mats",
                "Darkmoon card": "Darkmoon cards"}
# Calendar events (events.json) are forecast once they are this close.
CALENDAR_AHEAD_DAYS = 14


def words_re(words: list[str]) -> re.Pattern:
    return re.compile(r"(?<![\w'])(?:" + "|".join(words) + r")(?![\w'])", re.I)


def iso_ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def robust_sd(xs: list[float]) -> float:
    if len(xs) < 5:
        return 0.0
    med = statistics.median(xs)
    return 1.4826 * statistics.median(abs(x - med) for x in xs)


def pct(x: float | None) -> str:
    return "–" if x is None else f"{x:+.0f}%"


def gold(c: float | None) -> str:
    if not c:
        return "–"
    c = int(c)
    g, s = c // 10000, (c % 10000) // 100
    return f"{g:,}g" if g >= 100 else (f"{g}g {s}s" if g else f"{s}s")


class Ctx:
    """Price series, news bursts and measured outcomes, loaded once per run."""

    def __init__(self, db: sqlite3.Connection, now: float | None = None):
        self.db = db
        db.executescript(SCHEMA)
        row = db.execute("SELECT v FROM impact_meta WHERE k = 'model'").fetchone()
        if not row or row[0] != MODEL:
            db.execute("DELETE FROM impact_forecasts WHERE backtest = 1")
            db.execute("INSERT OR REPLACE INTO impact_meta VALUES ('model', ?)", (MODEL,))
            db.commit()
        self.now = now or time.time()
        self.cfg = json.load(open(os.path.join(ROOT, "news_impact.json"), encoding="utf-8"))
        wl = json.load(open(os.path.join(ROOT, "watchlist.json"), encoding="utf-8"))["items"]
        self.names = {x["id"]: x["name"] for x in wl}
        self.group_of = {x["id"]: x["group"] for x in wl}
        self.groups = sorted({x["group"] for x in wl}, key=lambda g: GROUP_ORDER.index(g) if g in GROUP_ORDER else 99)
        self.members = {g: [i for i in self.names if self.group_of[i] == g] for g in self.groups}
        self.H = self.cfg["horizons"]
        self.min_move = self.cfg["min_move_pct"]
        self.ev_rx = {k: words_re(v["patterns"]) for k, v in self.cfg["events"].items()}
        self.spec_rx = words_re(self.cfg["speculative"])
        self.up_rx = words_re(self.cfg["upcoming"])
        self.live_rx = words_re(["now live", "hotfix(es)?", "live now", "in effect", "applied", "goes live today"])
        self._load_series()
        self._baseline()
        self._seasonal()
        self._shocks()
        self._load_articles()
        self._cluster()

    # ---------- prices ----------
    def _load_series(self) -> None:
        self.ts: dict[int, list[float]] = {}
        self.px: dict[int, list[int]] = {}
        self.qty: dict[int, list[int]] = {}
        has = self.db.execute("SELECT name FROM sqlite_master WHERE name = 'watch_hourly'").fetchone()
        rows = self.db.execute("SELECT item, snapshot, price, quantity FROM watch_hourly ORDER BY item, snapshot"
                               ).fetchall() if has else []
        for item, snap, p, q in rows:
            if item not in self.names or not p:
                continue
            self.ts.setdefault(item, []).append(iso_ts(snap))
            self.px.setdefault(item, []).append(p)
            self.qty.setdefault(item, []).append(q)
        self.first = min((t[0] for t in self.ts.values()), default=self.now)
        self.last = max((t[-1] for t in self.ts.values()), default=0)

    def price_at(self, item: int, t: float, max_gap: float = 3 * 3600) -> int | None:
        ts = self.ts.get(item)
        if not ts:
            return None
        i = bisect.bisect_right(ts, t) - 1
        if i < 0 or t - ts[i] > max_gap:
            return None
        return self.px[item][i]

    def item_ret(self, item: int, t0: float, h: float) -> float | None:
        t1 = t0 + h * 3600
        ts = self.ts.get(item)
        if not ts or t1 > ts[-1]:
            return None
        a, b = self.price_at(item, t0), self.price_at(item, t1)
        return 100.0 * (b / a - 1) if a and b else None

    def group_ret(self, g: str, t0: float, h: float) -> float | None:
        rs = [r for r in (self.item_ret(i, t0, h) for i in self.members[g]) if r is not None]
        return statistics.median(rs) if len(rs) >= max(2, len(self.members[g]) // 2) else None

    def _baseline(self) -> None:
        """Normal noise: spread of moves over the same horizon from every hour we have."""
        self.sigma: dict[str, dict[int, float]] = {}
        self.item_sigma: dict[int, float] = {}
        start, end = int(self.first) // 3600 * 3600 + 3600, int(self.last)
        for g in self.groups:
            self.sigma[g] = {}
            for h in self.H:
                xs = [r for t in range(start, end - h * 3600, 3600 * (2 if h > 24 else 1))
                      if (r := self.group_ret(g, t, h)) is not None]
                self.sigma[g][h] = max(robust_sd(xs), 2.0) if xs else 10.0
        for i in self.names:
            xs = [r for t in range(start, end - 86400, 3600 * 2) if (r := self.item_ret(i, t, 24)) is not None]
            self.item_sigma[i] = max(robust_sd(xs), 2.0) if xs else 0.0

    def _seasonal(self) -> None:
        """Normal weekly pattern: median day-over-day move of each group by weekday, from watch_daily.

        Prices dip and rise on the same weekdays every raid week, and a lot of news lands on the same
        days, so this is taken out before a burst's move is credited to the news."""
        self.dow = {g: [0.0] * 7 for g in self.groups}
        has = self.db.execute("SELECT name FROM sqlite_master WHERE name = 'watch_daily'").fetchone()
        if not has:
            return
        d: dict[int, dict[str, int]] = {}
        for item, day, p in self.db.execute("SELECT item, day, price FROM watch_daily WHERE price > 0"):
            if item in self.names:
                d.setdefault(item, {})[day] = p
        days = sorted({k for v in d.values() for k in v})
        for g in self.groups:
            by: dict[int, list[float]] = {}
            for a, b in zip(days, days[1:]):
                rs = [100.0 * (d[i][b] / d[i][a] - 1) for i in self.members[g] if a in d.get(i, {}) and b in d[i]]
                if len(rs) >= max(2, len(self.members[g]) // 2):
                    by.setdefault(datetime.fromisoformat(b).weekday(), []).append(statistics.median(rs))
            self.dow[g] = [statistics.median(by[w]) if len(by.get(w, [])) >= 3 else 0.0 for w in range(7)]

    def _shocks(self) -> None:
        """How big a weak / medium / strong move is for each group, from its own history (beyond the weekly pattern)."""
        self.shock: dict[str, dict[int, dict[str, float]]] = {}
        start, end = int(self.first) // 3600 * 3600 + 3600, int(self.last)
        for g in self.groups:
            self.shock[g] = {}
            for h in self.H:
                # News shocks mostly play out in the first day and then partly revert, so the 72h anchor
                # uses the 24h move size; measured 72h moves take over once there are examples.
                hh = min(h, 24)
                xs = sorted(abs(r - self.seas(g, t, hh)) for t in range(start, end - hh * 3600, 3600 * 2)
                            if (r := self.group_ret(g, t, hh)) is not None)
                q = (lambda f: xs[min(len(xs) - 1, int(len(xs) * f))]) if len(xs) >= 10 else (lambda f: 0.0)
                self.shock[g][h] = {"weak": q(0.25), "medium": q(0.5), "strong": q(0.9)}

    def prior(self, etype: str, g: str, h: int) -> float:
        eff = self.cfg["events"][etype].get("effect", {}).get(g, "none")
        if eff in ("none", "", None):
            return 0.0
        sign = -1.0 if eff.startswith("-") else 1.0
        return round(sign * self.shock[g][h][eff.lstrip("+-")], 1)

    def seas(self, g: str, t0: float, h: int) -> float:
        """Expected move from the weekly pattern alone over [t0, t0 + h hours]."""
        days, total = h / 24, 0.0
        k = 0
        while days > 0:
            w = datetime.fromtimestamp(t0 + 43200 + k * 86400, timezone.utc).weekday()
            total += self.dow[g][w] * min(days, 1.0)
            days -= 1
            k += 1
        return total

    def median_7d(self, item: int) -> float | None:
        ts = self.ts.get(item)
        if not ts:
            return None
        lo = bisect.bisect_left(ts, ts[-1] - 7 * 86400)
        return statistics.median(self.px[item][lo:])

    def current(self, item: int) -> tuple[int | None, int | None]:
        if not self.ts.get(item):
            return None, None
        return self.px[item][-1], self.qty[item][-1]

    # ---------- news ----------
    def _load_articles(self) -> None:
        has = self.db.execute("SELECT name FROM sqlite_master WHERE name = 'news_posts'").fetchone()
        rows = self.db.execute("SELECT id, created, title, summary, blue, items, link FROM news_posts ORDER BY created"
                               ).fetchall() if has else []
        self.articles = []
        for aid, created, title, summary, blue, items, link in rows:
            m = self.match(title, summary or "")
            self.articles.append({"id": aid, "created": created, "title": title, "summary": summary or "",
                                  "blue": blue, "items": json.loads(items or "[]"), "link": link, **m})
        self.articles += self._calendar()
        self.articles.sort(key=lambda a: a["created"])
        self.by_id = {a["id"]: a for a in self.articles}

    def _calendar(self) -> list[dict]:
        """Dated events from events.json, treated like news articles of their kind.

        Past events are learned from like any news burst; events in the next CALENDAR_AHEAD_DAYS get
        a forecast ahead of time. Unconfirmed dates are scaled down like announced-but-not-live news."""
        try:
            cal = json.load(open(os.path.join(ROOT, "events.json"), encoding="utf-8"))
        except FileNotFoundError:
            return []
        out = []
        for e in cal.get("events", []):
            kind = e.get("kind")
            if kind not in self.cfg["events"]:
                continue
            t = iso_ts(e["when"] if "T" in e["when"] else e["when"] + "T00:00:00Z")
            if t > self.now + CALENDAR_AHEAD_DAYS * 86400:
                continue
            confirmed = e.get("confirmed", True)
            flags = ["calendar event"] + ([] if confirmed else ["date not confirmed"])
            out.append({"id": f"cal:{e['when']}:{kind}", "created": t, "title": e["title"], "summary": "",
                        "blue": 1 if confirmed else 0, "items": [], "link": e.get("source"), "cal": True,
                        "types": {kind: 1.0}, "factor": 1.0 if confirmed else self.cfg["upcoming_factor"],
                        "flags": flags})
        return out

    def match(self, title: str, summary: str) -> dict:
        types = {}
        for k, rx in self.ev_rx.items():
            if rx.search(title):
                types[k] = 1.0
            elif rx.search(summary):
                types[k] = 0.5  # only the summary mentions it: half weight
        flags, factor = [], 1.0
        if title.rstrip().endswith("?") or self.spec_rx.search(title):
            flags.append("speculative")
            factor = self.cfg["speculative_factor"]
        elif self.up_rx.search(title) and not self.live_rx.search(title):
            flags.append("announced, not live yet")
            factor = self.cfg["upcoming_factor"]
        return {"types": types, "factor": factor, "flags": flags}

    def _cluster(self) -> None:
        """Group typed articles into bursts and measure each burst's price moves."""
        self.clusters: list[dict] = []
        gap = self.cfg["cluster_hours"] * 3600
        cur = None
        for a in self.articles:
            if not a["types"]:
                continue
            if a["factor"] < self.cfg["upcoming_factor"]:
                # Speculation is shown and forecast, but never starts or joins a burst that is learned from.
                self.clusters.append({"t0": a["created"], "members": [a["id"]], "types": {}})
                a["cluster"] = len(self.clusters) - 1
                continue
            if cur is not None and a["created"] - self.clusters[cur]["t0"] <= gap:
                self.clusters[cur]["members"].append(a["id"])
            else:
                self.clusters.append({"t0": a["created"], "members": [a["id"]], "types": {}})
                cur = len(self.clusters) - 1
            a["cluster"] = cur
            c = self.clusters[cur]
            for k, w in a["types"].items():
                c["types"][k] = max(c["types"].get(k, 0), w)
        share = self.cfg.get("provisional_share", 0.5)
        for c in self.clusters:
            c["raw"], c["groups"], c["prov"] = {}, {}, {}
            elapsed = (self.last - c["t0"]) / 3600
            for g in self.groups:
                c["raw"][g], c["groups"][g], c["prov"][g] = {}, {}, {}
                for h in self.H:
                    r, used, prov = self.group_ret(g, c["t0"], h), h, False
                    if r is None and elapsed >= max(6, share * h) and elapsed < h:
                        # Burst still under way: count the move so far.
                        used = int(elapsed)
                        r, prov = self.group_ret(g, c["t0"], used), True
                    c["raw"][g][h] = r
                    c["prov"][g][h] = prov and r is not None
                    # Credit the news only with the move beyond the normal weekly pattern.
                    c["groups"][g][h] = None if r is None else r - self.seas(g, c["t0"], used)
            c["items"] = {i: {h: self.item_ret(i, c["t0"], h) for h in self.H} for i in self.names}

    def observed(self, etype: str, g: str, h: int, exclude: int | None = None) -> list[float]:
        return [c["groups"][g][h] for n, c in enumerate(self.clusters)
                if n != exclude and c["types"].get(etype, 0) >= 1.0 and c["groups"][g][h] is not None]

    def chatter(self, g: str, hours: int = 48) -> dict | None:
        if not self.db.execute("SELECT name FROM sqlite_master WHERE name = 'social_posts'").fetchone():
            return None
        rows = self.db.execute("SELECT dir FROM social_posts WHERE created >= ? AND tags LIKE ?",
                               (int(self.now - hours * 3600), f'%"{g}"%')).fetchall()
        if not rows:
            return None
        up, down = sum(d > 0 for (d,) in rows), sum(d < 0 for (d,) in rows)
        return {"n": len(rows), "up": up, "down": down}

    # ---------- forecast ----------
    def forecast(self, art: dict, exclude: int | None = None) -> dict | None:
        types, factor = art["types"], art["factor"]
        if not types:
            return None
        k = self.cfg["prior_weight"]
        out_groups = []
        for g in self.groups:
            per_h, main, est24 = {}, None, {}
            for h in (24, 72):
                ests = []
                for t, w in types.items():
                    prior = self.prior(t, g, h)
                    obs = self.observed(t, g, h, exclude)
                    if h == 72 and not obs and est24.get(t, (0, 0))[1]:
                        prior = est24[t][0]  # no 72h history yet: assume the measured 24h move holds
                    est = (sum(obs) + k * prior) / (len(obs) + k)
                    if h == 24:
                        est24[t] = (est, len(obs))
                    ests.append({"type": t, "est": est * w, "n": len(obs), "obs": obs, "prior": prior})
                ests.sort(key=lambda e: -abs(e["est"]))
                total = (ests[0]["est"] + 0.3 * sum(e["est"] for e in ests[1:])) * factor
                total = max(-70.0, min(70.0, total))  # WoW prices can halve or double after big news
                per_h[h] = {"pred": round(total, 1), "main": ests[0]}
                if h == 24:
                    main = ests[0]
            n24, n72 = per_h[24]["pred"], per_h[72]["pred"]  # news effect alone
            s24, s72 = self.seas(g, art["created"], 24), self.seas(g, art["created"], 72)
            e24, e72 = round(n24 + s24, 1), round(n72 + s72, 1)  # what the price should do, all in
            # Judge confidence on the horizon with the most real examples (ties: the bigger move).
            n_obs = {h: len(per_h[h]["main"]["obs"]) for h in (24, 72)}
            lead_h = max((24, 72), key=lambda h: (n_obs[h], abs(per_h[h]["pred"])))
            lead = n24 if lead_h == 24 else n72
            obs = per_h[lead_h]["main"]["obs"]
            n = len(obs)
            hits = sum((o > 0) == (lead > 0) for o in obs if abs(o) >= 1) if lead else 0
            hit_rate = hits / n if n else 0.0
            snr = abs(lead) / self.sigma[g][lead_h]
            if abs(lead) < self.min_move:
                score, level = 0, "None"
            else:
                score = min(n, 4) * 12 + (hit_rate * 25 if n else 0) + min(snr, 1.5) / 1.5 * 20 + (7 if art["blue"] else 0)
                if "speculative" in art["flags"]:
                    score = min(score, 30)
                score = int(round(score))
                level = "High" if score >= 70 else "Medium" if score >= 45 else "Low"
            risk_pts = (2 if self.sigma[g][24] > 20 else 1 if self.sigma[g][24] > 10 else 0)
            risk_pts += 1 if n < 3 else (1 if hit_rate < 0.67 else 0)  # few examples, or examples that disagree
            qtys = [q for q in (self.current(i)[1] for i in self.members[g]) if q is not None]
            if qtys and statistics.median(qtys) < 30:
                risk_pts += 1
            risk = "High" if risk_pts >= 3 else "Medium" if risk_pts == 2 else "Low"
            since, supply = None, None
            if self.last > art["created"] + 1800:
                since = self.group_ret(g, art["created"], min((self.last - art["created"]) / 3600, 72))
                ratios = []
                for i in self.members[g]:
                    ts = self.ts.get(i)
                    j = bisect.bisect_right(ts, art["created"]) - 1 if ts else -1
                    if j >= 0 and self.qty[i][j] and art["created"] - ts[j] <= 3 * 3600:
                        ratios.append(self.qty[i][-1] / self.qty[i][j])
                supply = round(statistics.median(ratios), 2) if ratios else None
            items = []
            gsig = statistics.median([self.item_sigma[i] for i in self.members[g] if self.item_sigma.get(i)] or [1])
            for i in self.members[g]:
                beta = max(0.5, min(2.0, (self.item_sigma.get(i) or gsig) / gsig))
                named = i in art["items"]
                boost = 1.5 if named else 1.0
                price, q = self.current(i)
                if price is None:
                    continue
                items.append({"id": i, "n": self.names[i], "e24": round(max(-90.0, n24 * beta * boost + s24), 1),
                              "e72": round(max(-90.0, n72 * beta * boost + s72), 1), "named": named, "price": price, "qty": q,
                              "med7": self.median_7d(i)})
            items.sort(key=lambda x: (-x["named"], -max(abs(x["e24"]), abs(x["e72"]))))
            out_groups.append({
                "g": g, "e24": e24, "e72": e72, "n24": n24, "n72": n72, "s24": round(s24, 1),
                "s72": round(s72, 1), "level": level, "score": score, "risk": risk,
                "n": n, "hits": hits, "main": main["type"], "since": since,
                "past": [round(o, 1) for o in obs], "sigma24": round(self.sigma[g][24], 1),
                "supply": supply, "action": self.action(e24, e72, level, s24, s72, since), "items": items[:6], "chatter": self.chatter(g),
            })
        main_types = sorted(types, key=lambda t: -types[t])
        return {"types": [{"k": t, "label": self.cfg["events"][t]["label"], "why": self.cfg["events"][t]["why"],
                           "w": types[t]} for t in main_types],
                "flags": art["flags"], "factor": factor, "groups": out_groups}

    def action(self, e24: float, e72: float, level: str, s24: float = 0, s72: float = 0,
               since: float | None = None) -> str:
        m = self.min_move
        weekly = (f" The normal weekly pattern alone is {s24:+.0f}% over the next day."
                  if abs(s24) >= m else "")
        if level == "None":
            return "No clear move from this news." + weekly
        if max(abs(e24), abs(e72)) < m:
            return "News and the weekly pattern roughly cancel out: no clear move expected."
        big = e24 if abs(e24) >= abs(e72) else e72
        if since is not None and (since > 0) == (big > 0) and abs(since) >= abs(big):
            if big < 0:
                return (f"The expected drop has already happened ({since:+.0f}% so far vs {big:+.0f}% expected). "
                        "Selling now locks in the low. Buy only small amounts, and only once listed supply stops growing.")
            return (f"The expected rise has already happened ({since:+.0f}% so far vs {big:+.0f}% expected). "
                    "Don't chase it: sell into the rise if you hold stock.")
        if level == "Low":
            lead = e24 if abs(e24) >= abs(e72) else e72
            return (f"Leaning {'up' if lead > 0 else 'down'} ({lead:+.0f}%), but the signal is weak: "
                    "trade small or wait for the price to confirm." + weekly)
        if e24 <= -m and e72 >= e24 + max(m, 0.25 * abs(e24)):
            return (f"Expect a dip in the first day ({e24:+.0f}%), then a partial recovery ({e72:+.0f}% at 72h). "
                    "Sell now if you hold stock; buy back about 24h after the news.")
        if min(e24, e72) <= -m:
            when = "24h" if e24 <= e72 else "1-3 days"
            return f"Sell stock you hold now. Hold off buying until it has dropped (about {min(e24, e72):+.0f}% in {when})."
        if e72 >= e24:
            return f"Buy now while it's cheap; list at about {e72:+.0f}% within 3 days."
        return f"Buy now and sell within a day (about {e24:+.0f}%); the gain tends to fade by 72h."

    # ---------- track record ----------
    def record(self, art: dict, fc: dict, backtest: bool) -> None:
        for gr in fc["groups"]:
            for h in (24, 72):
                self.db.execute("INSERT OR IGNORE INTO impact_forecasts VALUES (?,?,?,?,?,?,?,?,NULL,?)",
                                (art["id"], gr["g"], h, int(self.now), int(art["created"]), gr[f"e{h}"],
                                 gr["level"], gr["score"], int(backtest)))

    def grade(self) -> int:
        rows = self.db.execute("SELECT article, grp, horizon, t0 FROM impact_forecasts WHERE actual IS NULL").fetchall()
        n = 0
        for aid, g, h, t0 in rows:
            if g in self.members and t0 + h * 3600 <= self.last:
                r = self.group_ret(g, t0, h)
                if r is not None:
                    self.db.execute("UPDATE impact_forecasts SET actual = ? WHERE article = ? AND grp = ? AND horizon = ?",
                                    (round(r, 2), aid, g, h))
                    n += 1
        return n

    def track(self) -> dict:
        """Hit rate by confidence level for directional forecasts that have been graded."""
        out: dict = {}
        for backtest, level, pred, actual in self.db.execute(
                "SELECT backtest, conf, pred, actual FROM impact_forecasts WHERE actual IS NOT NULL AND ABS(pred) >= ?",
                (self.min_move,)):
            key = "backtest" if backtest else "live"
            d = out.setdefault(key, {}).setdefault(level, [0, 0])
            d[0] += (pred > 0) == (actual > 0)
            d[1] += 1
        return out

    def run(self, new_ids: set[str]) -> dict[str, dict]:
        """Forecast every typed article not forecast yet, grade old forecasts. Returns forecasts by article id."""
        done = {r[0] for r in self.db.execute("SELECT DISTINCT article FROM impact_forecasts")}
        out = {}
        for a in self.articles:
            if not a["types"] or a["id"] in done:
                continue
            # A calendar event forecast before it happens is a real (live) forecast.
            backtest = a["id"] not in new_ids and not (a.get("cal") and a["created"] > self.now)
            fc = self.forecast(a, exclude=a["cluster"] if backtest else None)
            if fc:
                self.record(a, fc, backtest)
                out[a["id"]] = fc
        self.grade()
        self.db.commit()
        return out


# ---------- presentation ----------
ARROW = {True: "🔺", False: "🔻"}


def track_line(track: dict) -> str:
    parts = []
    for key, label in (("live", "live"), ("backtest", "backtest")):
        d = track.get(key)
        if not d:
            continue
        bits = [f"{lv} {d[lv][0]}/{d[lv][1]}" for lv in ("High", "Medium", "Low") if lv in d]
        parts.append(f"{label}: " + ", ".join(bits))
    return ("Forecast track record (right direction): " + "; ".join(parts)) if parts else \
        "Forecast track record: nothing graded yet."


def discord_lines(fc: dict, dash: str, track: dict) -> list[str]:
    """Plain-text forecast block for a Discord embed description."""
    t = fc["types"]
    lines = ["**Price forecast** · news type: " + t[0]["label"] +
             (" (also: " + ", ".join(x["label"] for x in t[1:3]) + ")" if len(t) > 1 else "")]
    if fc["flags"] and fc["factor"] < 1:
        lines.append("_" + ", ".join(fc["flags"]).capitalize() + ": forecast scaled down._")
    for gr in fc["groups"]:
        name = GROUP_PLURAL.get(gr["g"], gr["g"])
        if gr["level"] == "None":
            lines.append(f"➖ **{name}**: no clear move expected.")
            continue
        lead = gr["n24"] if abs(gr["n24"]) >= abs(gr["n72"]) else gr["n72"]
        base = (f"{gr['hits']} of {gr['n']} similar past news moved this way" if gr["n"]
                else "no past example yet: sized from typical big moves in our price history")
        lines.append(f"{ARROW[lead > 0]} **{name}**: {pct(gr['e24'])} in 24h, {pct(gr['e72'])} by 72h · "
                     f"confidence **{gr['level']}** ({gr['score']}/100) · risk **{gr['risk']}** · {base}")
        if abs(gr["s24"]) >= 3 or abs(gr["s72"]) >= 3:
            lines.append(f"   News effect {pct(gr['n24'])} / {pct(gr['n72'])}, plus the usual weekly swing "
                         f"{pct(gr['s24'])} / {pct(gr['s72'])} for these days.")
        if gr["since"] is not None:
            sup = f"; listed supply x{gr['supply']:.1f}" if gr.get("supply") else ""
            lines.append(f"   Since the article was posted: price {pct(gr['since'])}{sup}.")
        lines.append(f"   ➜ {gr['action']}")
        named = [x for x in gr["items"] if x["named"]]
        top = (named + [x for x in gr["items"] if not x["named"]])[:3]
        if top and gr["level"] != "Low":
            lines.append("   Items: " + ", ".join(
                f"[{x['n']}]({dash}/#item={x['id']}) {pct(x['e24'] if abs(x['e24']) >= abs(x['e72']) else x['e72'])}"
                f" (now {gold(x['price'])}{', named' if x['named'] else ''})" for x in top))
        ch = gr["chatter"]
        if ch and ch["n"] >= 3:
            mood = "expecting a rise" if ch["up"] > 1.5 * ch["down"] else "expecting a drop" if ch["down"] > 1.5 * ch["up"] else "mixed"
            lines.append(f"   YouTube chatter, 48h: {ch['n']} comments, {mood}.")
    lines.append(track_line(track))
    return lines


def upcoming(ctx: Ctx, days: int = 30) -> list[dict]:
    """Events from events.json in the next `days` days (recurring ones: next time only), with forecasts
    for those close enough to have one."""
    try:
        cal = json.load(open(os.path.join(ROOT, "events.json"), encoding="utf-8"))
    except FileNotFoundError:
        return []
    out = []
    past = [a for a in ctx.articles if a.get("cal") and a["created"] < ctx.now]
    for e in cal.get("events", []):
        t = iso_ts(e["when"] if "T" in e["when"] else e["when"] + "T00:00:00Z")
        if ctx.now - 86400 <= t <= ctx.now + days * 86400:
            # What prices did around past calendar events of the same kind: the run-up in the 3 days
            # before (stocking up) and the move in the 3 days after.
            before = []
            for p in past:
                if p["types"].get(e.get("kind")) and p["created"] != t:
                    row = {"ti": p["title"], "t": int(p["created"]), "g": {}}
                    for g in ctx.groups:
                        pre, post = ctx.group_ret(g, p["created"] - 72 * 3600, 72), ctx.group_ret(g, p["created"], 72)
                        if pre is not None or post is not None:
                            row["g"][g] = [None if pre is None else round(pre, 1), None if post is None else round(post, 1)]
                    if row["g"]:
                        before.append(row)
            a = ctx.by_id.get(f"cal:{e['when']}:{e.get('kind')}")
            fc = ctx.forecast(a) if a else None
            out.append({"t": int(t), "ti": e["title"], "k": e.get("kind"), "u": e.get("source"),
                        "ok": e.get("confirmed", True), "note": e.get("note"),
                        "label": ctx.cfg["events"].get(e.get("kind"), {}).get("label"), "past": before,
                        "groups": [{k: g[k] for k in ("g", "e24", "e72", "level", "score", "risk", "n", "action")}
                                   for g in fc["groups"]] if fc else None})
    for r in cal.get("recurring", []):
        try:
            tz = ZoneInfo(r.get("tz", "UTC"))
        except Exception:
            tz = timezone.utc
        local = datetime.fromtimestamp(ctx.now, tz)
        hh, mm = (int(x) for x in r.get("time", "00:00").split(":"))
        nxt = local.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(days=(r["weekday"] - local.weekday()) % 7)
        if nxt.timestamp() <= ctx.now:
            nxt += timedelta(days=7)
        out.append({"t": int(nxt.timestamp()), "ti": r["title"], "k": r.get("kind"), "ok": r.get("confirmed", True),
                    "note": r.get("note"), "every": "week", "groups": None})
    out.sort(key=lambda x: x["t"])
    return out


def upcoming_lines(ctx: Ctx, days: int = 7) -> list[str]:
    """Plain-text 'coming up' block for the Discord daily summary."""
    lines = []
    for ev in upcoming(ctx, days):
        if ev["t"] < ctx.now or ev.get("every"):
            continue
        when = datetime.fromtimestamp(ev["t"], timezone.utc).astimezone(ZoneInfo("America/New_York"))
        head = f"📅 **{ev['ti']}** · {when:%a %b %-d, %-I:%M %p} ET" + ("" if ev["ok"] else " (date not confirmed)")
        lines.append(head)
        for p in ev.get("past", [])[-1:]:
            bits = [f"{GROUP_PLURAL.get(g, g)} {pct(v[0])} before / {pct(v[1])} after" for g, v in p["g"].items()
                    if g in ("Herb", "Flask", "Elixir", "Potion", "Darkmoon card")]
            if bits:
                lines.append(f"   Last time ({p['ti']}): " + ", ".join(bits) + " (3 days each side).")
        for g in ev["groups"] or []:
            if g["level"] in ("None", "Low"):
                continue
            lines.append(f"   {GROUP_PLURAL.get(g['g'], g['g'])}: {pct(g['e24'])} in the 24h after, {pct(g['e72'])} by 72h "
                         f"(confidence {g['level']}, {g['n']} past examples) ➜ {g['action']}")
    return lines


def dashboard_json(ctx: Ctx, days: int = 21) -> dict:
    """Recent forecasts with what really happened, measured effect of each news type, track record."""
    stored = {}
    for aid, g, h, made, pred, conf, score, actual, bt in ctx.db.execute(
            "SELECT article, grp, horizon, made_at, pred, conf, score, actual, backtest FROM impact_forecasts"):
        stored.setdefault(aid, {"bt": bt, "made": made, "g": {}})["g"].setdefault(g, {})[h] = actual
    recent = []
    for a in reversed(ctx.articles):
        if a["created"] < ctx.now - days * 86400 or not a["types"]:
            continue
        backtest = stored.get(a["id"], {}).get("bt", 1)
        fc = ctx.forecast(a, exclude=a["cluster"] if backtest else None)
        if not fc:
            continue
        for gr in fc["groups"]:
            gr["actual"] = {h: ctx.group_ret(gr["g"], a["created"], h) for h in ctx.H}
        recent.append({"id": a["id"], "t": a["created"], "ti": a["title"], "u": a["link"], "bl": a["blue"],
                       "bt": backtest, **fc})
    types = []
    for k, ev in ctx.cfg["events"].items():
        row = {"k": k, "label": ev["label"], "why": ev["why"], "g": {}}
        for g in ctx.groups:
            row["g"][g] = {str(h): {"obs": [round(x, 1) for x in ctx.observed(k, g, h)],
                                    "prior": ctx.prior(k, g, h)}
                           for h in ctx.H}
        row["n"] = sum(1 for c in ctx.clusters if c["types"].get(k, 0) >= 1.0)
        types.append(row)
    return {"built": int(ctx.now), "groups": ctx.groups, "sigma": ctx.sigma, "track": ctx.track(),
            "history_from": int(ctx.first), "recent": recent[:25], "types": types, "upcoming": upcoming(ctx, 60)}


def main() -> int:
    db = sqlite3.connect(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AH_DB", "data/ah.sqlite"))
    ctx = Ctx(db)
    print(f"Prices from {datetime.fromtimestamp(ctx.first, timezone.utc):%Y-%m-%d %H:%M} to "
          f"{datetime.fromtimestamp(ctx.last, timezone.utc):%Y-%m-%d %H:%M} UTC; {len(ctx.clusters)} news bursts.")
    print("Normal noise (robust SD of group moves):",
          {g: {h: round(s, 1) for h, s in v.items()} for g, v in ctx.sigma.items()})
    for n, c in enumerate(ctx.clusters):
        print(f"\nBurst {n} {datetime.fromtimestamp(c['t0'], timezone.utc):%m-%d %H:%M} types={c['types']}")
        for aid in c["members"]:
            print("   ", ctx.by_id[aid]["title"][:90], ctx.by_id[aid]["flags"] or "")
        for g in ctx.groups:
            print(f"   {g:7}", "  ".join(f"{h}h {pct(c['groups'][g][h])}" for h in ctx.H))
    print("Weekly pattern (median day move by weekday Mon..Sun):", {g: [round(x) for x in v] for g, v in ctx.dow.items()})
    print("\nBacktest forecasts (each burst left out of its own forecast):")
    tally: dict = {}
    for a in ctx.articles:
        if a["types"] and a["created"] >= ctx.now - 21 * 86400:
            fc = ctx.forecast(a, exclude=a["cluster"])
            print(f"\n{a['title'][:90]}")
            for gr in fc["groups"]:
                act = {h: ctx.group_ret(gr["g"], a["created"], h) for h in (24, 72)}
                for h in (24, 72):
                    if act[h] is not None and abs(gr[f"e{h}"]) >= ctx.min_move:
                        t = tally.setdefault(gr["level"], [0, 0])
                        t[0] += (gr[f"e{h}"] > 0) == (act[h] > 0)
                        t[1] += 1
                print(f"   {gr['g']:7} pred 24h {pct(gr['e24'])} 72h {pct(gr['e72'])} conf {gr['level']}({gr['score']}) "
                      f"risk {gr['risk']} | actual 24h {pct(act[24])} 72h {pct(act[72])} | {gr['action']}")
    print("\nBacktest direction hits by confidence (articles share bursts, so these overlap):", tally)
    return 0


if __name__ == "__main__":
    sys.exit(main())
