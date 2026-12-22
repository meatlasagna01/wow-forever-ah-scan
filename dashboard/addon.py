"""In-game addon files for the dashboard site: today's flip targets and the addon zip.

Writes, under <site>/addon/:
  Targets.lua           flip picks whose sell window isn't over, from data/flips.json
  ForeverAHAlerts.zip   the addon (addon/ForeverAHAlerts) with that Targets.lua inside
  version.txt           addon version, so the Windows updater knows when to fetch a new zip
"""

from __future__ import annotations

import json
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
NAME = "ForeverAHAlerts"
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "addon", NAME)


def lua_str(s: str) -> str:
    return '"' + re.sub(r'[\\"]', lambda m: "\\" + m.group(), re.sub(r"[\x00-\x1f]", " ", s)) + '"'


def epoch(naive_et: str, hours: int = 0) -> int:
    return int((datetime.fromisoformat(naive_et).replace(tzinfo=ET).astimezone(timezone.utc) + timedelta(hours=hours)).timestamp())


def targets_lua(flips: dict, now: datetime) -> tuple[str, int]:
    win, t = flips["win"], int(now.timestamp())
    picks = [p for p in flips["picks"] if epoch(p["sell"], win) > t]
    picks.sort(key=lambda p: (p["day"], p["pred"]), reverse=True)   # today's best first
    lines = [
        "  { " + ", ".join([
            f"id = {int(p['id'])}", f"name = {lua_str(p['n'] or 'Item ' + str(p['id']))}",
            f"buy = {int(p['buy_at'])}", f"sell = {int(p['sell_at'])}",
            f"buyFrom = {epoch(p['buy'])}", f"buyTo = {epoch(p['buy'], win)}",
            f"sellFrom = {epoch(p['sell'])}", f"sellTo = {epoch(p['sell'], win)}",
            f"gain = {float(p['pred']):.4f}"]) + " },"
        for p in picks]
    day = now.astimezone(ET).date().isoformat()
    head = (f'ForeverAHAlerts_Targets = {{ format = 1, built = {t}, day = "{day}", '
            f'preview = {"true" if flips.get("preview") else "false"}, items = {{')
    return "\n".join(["-- Written by the dashboard build. Prices are in copper, times are UTC epoch seconds.",
                      head, *lines, "} }", ""]), len(picks)


def build(out: str, now: datetime | None = None) -> int:
    with open(os.path.join(out, "data", "flips.json"), encoding="utf-8") as f:
        text, n = targets_lua(json.load(f), now or datetime.now(timezone.utc))
    dest = os.path.join(out, "addon")
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "Targets.lua"), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    with zipfile.ZipFile(os.path.join(dest, f"{NAME}.zip"), "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(os.listdir(SRC)):
            if name != "Targets.lua":
                z.write(os.path.join(SRC, name), f"{NAME}/{name}")
        z.writestr(f"{NAME}/Targets.lua", text)
    with open(os.path.join(SRC, f"{NAME}.toc"), encoding="utf-8") as f:
        version = re.search(r"^## Version:\s*(\S+)", f.read(), re.M).group(1)
    with open(os.path.join(dest, "version.txt"), "w", encoding="utf-8") as f:
        f.write(version + "\n")
    return n


if __name__ == "__main__":
    print(f"{build(sys.argv[1] if len(sys.argv) > 1 else 'site')} targets")
