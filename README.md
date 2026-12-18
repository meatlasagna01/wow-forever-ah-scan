# WoW Forever AH scan

Personal tracker for the WoW Forever auction house (US, PvP rule set, Horde),
using the [Undermine Exchange API](https://undermine.exchange/api.html).

- `collector/collect.py` pulls one snapshot (price and quantity of every item on sale)
  and stores it in SQLite. Hourly rows are kept 30 days and rolled into daily candles.
- `alerts/alerts.py` posts Discord buy alerts after each new snapshot and a daily summary at 9 AM Eastern (secret `DISCORD_WEBHOOK_URL`).
- `watchlist.json` lists priority items (flasks, herbs, elixirs): full hourly history kept forever, gaps refilled from the API each run, extra alerts, and an append-only CSV backup on the `watch-history` branch.
- `collector/blizzard.py` pulls every individual listing from Blizzard's API (house 113, PvP Horde; secrets `BNET_CLIENT_ID`/`BNET_CLIENT_SECRET`) for price walls and better sales estimates.
- `collector/social.py` reads WoW Forever economy chatter through free official APIs, set in `social.json`: YouTube comments on recent gold/economy videos (secret `YOUTUBE_API_KEY`). Reddit is supported too but closed new API apps in Oct 2026. Posts are tagged by item and tone (shortage, demand, supply cut, flood, more supply), and the dashboard charts mentions under each item's price. Only tagged posts are stored (120 days); the rest are just counted.
- `collector/news.py` reads Wowhead's WoW Forever news RSS feed (`news/rss/forever`), which also writes up Blizzard blue posts and hotfixes. Each article is marked as a blue post or not and given an economy score from the words in `news.json` plus watchlist items. Economy news shows in a "News and blue posts" panel, as flags on item price charts, and score 7+ goes to Discord. No new secrets needed. The Blizzard forums are not read (their terms ban automated access).
- `collector/impact.py` turns news into price forecasts for the watchlist groups (herbs, flasks, elixirs). Each article is matched to kinds of news in `news_impact.json` (more herbs, cheaper recipes, raid nerfs, ban waves, vendors...). It measures what prices did 6h, 24h and 72h after past news of the same kind, beyond the normal weekly pattern, Until a kind of news has history, the forecast is anchored to this game's own past swings (a small, typical or very large 24h move for that group, from `news_impact.json` weak/medium/strong), not to a fixed guess; one real example already outweighs the anchor. Each forecast has confidence (Low/Medium/High, 0-100) and risk, a plain "what to do", items most likely to move, how far prices and listed supply have already moved, and YouTube chatter. Forecasts are stored in `impact_forecasts` and graded at 24h/72h, so the track record shows how often each confidence level was right. They go out with the Discord news alert (also for lower-score articles when confidence is Medium or High) and show in a "News price forecasts" dashboard panel. Text report: `python3 collector/impact.py data/ah.sqlite`.
- `dashboard/` builds the static dashboard, deployed to Cloudflare Pages.
- `.github/workflows/collect.yml` runs it every 30 minutes and saves the database to the
  `data` branch (`ah.sqlite.xz`, xz-compressed SQLite), force-pushed as one commit so the repo stays small.

Setup: add the API key as the Actions secret `UE_API_KEY`.

Data is for personal use only, per the Undermine Exchange API terms.
