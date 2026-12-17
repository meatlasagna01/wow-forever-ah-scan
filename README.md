# WoW Forever AH scan

Personal tracker for the WoW Forever auction house (US, PvP rule set, Horde),
using the [Undermine Exchange API](https://undermine.exchange/api.html).

- `collector/collect.py` pulls one snapshot (price and quantity of every item on sale)
  and stores it in SQLite. Hourly rows are kept 30 days and rolled into daily candles.
- `alerts/alerts.py` posts Discord buy alerts after each new snapshot and a daily summary at 9 AM Eastern (secret `DISCORD_WEBHOOK_URL`).
- `watchlist.json` lists priority items (flasks, herbs, elixirs): full hourly history kept forever, gaps refilled from the API each run, extra alerts, and an append-only CSV backup on the `watch-history` branch.
- `collector/blizzard.py` pulls every individual listing from Blizzard's API (house 113, PvP Horde; secrets `BNET_CLIENT_ID`/`BNET_CLIENT_SECRET`) for price walls and better sales estimates.
- `collector/social.py` reads WoW Forever economy chatter through free official APIs, set in `social.json`: YouTube comments on recent gold/economy videos (secret `YOUTUBE_API_KEY`) and Bluesky posts (secrets `BSKY_HANDLE`, `BSKY_APP_PASSWORD`). Reddit is supported too but closed new API apps in Oct 2026. Posts are tagged by item and tone (shortage, demand, supply cut, flood, more supply), and the dashboard charts mentions under each item's price. Only tagged posts are stored (120 days); the rest are just counted.
- `dashboard/` builds the static dashboard, deployed to Cloudflare Pages.
- `.github/workflows/collect.yml` runs it every 30 minutes and saves the database to the
  `data` branch (`ah.sqlite.xz`, xz-compressed SQLite), force-pushed as one commit so the repo stays small.

Setup: add the API key as the Actions secret `UE_API_KEY`.

Data is for personal use only, per the Undermine Exchange API terms.
