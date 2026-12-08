# WoW Forever auction house price database

Pulls the auction data that your addons already save (Auctionator,
ForeverForge Auction, Crafter's Journal) out of the WoW Forever
SavedVariables files into a local SQLite database, `wow_ah.sqlite`. It keeps
every price ever scanned, so you get history after the addons themselves
forget it: ForeverForge keeps 14 days, Auctionator 21 days per item, and
Crafter's Journal keeps only its latest scan. Reports in the terminal find
buy-low candidates, volatility, margins, stale items and day-of-week patterns.

Standard library only (Python 3.10+). The scripts **only read** the game
folder: each changed file is copied into `snapshots/` and parsed from that
copy. Nothing runs in the game.

## Setup

1. Check `config.json`: `wow_forever_dir` must point at your `_forever_`
   folder (default `C:/Program Files (x86)/World of Warcraft/_forever_`).
2. First ingest:

   ```powershell
   python ah_ingest.py
   ```

3. Automatic ingest every 15 minutes and at logon (current user, no admin rights):

   ```powershell
   powershell -ExecutionPolicy Bypass -File install_task.ps1
   ```

   Remove it with `install_task.ps1 -Uninstall`. The log is in `logs/ingest.log`.

**Why a scheduled task and not a watcher:** the game writes SavedVariables
only on `/reload` or logout, so checking every 15 minutes loses nothing. A
run with nothing new only stats about a dozen files, and no long-running
process can die quietly. A file written less than `file_stable_seconds`
(20 s) ago is left for the next run, so a file the game is still writing is
never read.

## Getting good data (scan cadence)

- ForeverForge's "Scan the auction house when you open it" setting (on by
  default) does a full scan in under a minute, at most once every 15
  minutes. Crafter's Journal reads that same scan. You don't need
  Auctionator's own auto-scan.
- **Open the AH once or twice a day, at different times of day, then
  `/reload`** (or log out) so the files get written. Regular daily scans are
  what make the trend, volatility and day-of-week reports meaningful.
- Ingest at least every **14 days**, or ForeverForge's oldest days are gone
  before they reach the database. The scheduled task takes care of this as
  long as the PC is on.

## Reports

```powershell
python ah_report.py status                       # ingest log, coverage per day
python ah_report.py buylow                       # latest low vs median of earlier days
python ah_report.py buylow --min-days 5 --min-median 1g --min-qty 5 --sort profit
python ah_report.py volatility                   # robust dispersion, spread, CV
python ah_report.py margin --item 2840 --qty 20  # one item; defaults buy=latest, sell=median
python ah_report.py margin --item "copper bar" --buy 30s --sell 45s --qty 20 --duration 24
python ah_report.py margin                       # margin for the whole buy-low list
python ah_report.py stale                        # gone from the latest full scan
python ah_report.py stale --days 14              # not seen for 14+ days
python ah_report.py dow                          # day-of-week index (noise for now)
python ah_report.py item 2840                    # full day-by-day history, all sources
python ah_report.py item "thunder applejack"
```

Every report takes `--ah PvE-Neutral` (default `PvE-Horde`), `--csv`
(money in copper) and `--out FILE`. Money accepts `1g20s5c`, `250s` or
plain copper. Defaults (minimum days, minimum median price, minimum median
quantity, maximum age, outlier cap) live in `config.json`.

Things to keep in mind:

- **Thin history.** Most items have only 1 to 3 days so far. Medians,
  quartiles and the day-of-week index will become meaningful only after a
  few weeks of regular scanning.
- **"Usual price" can be fake.** For junk and rare items, the median of
  earlier days is often one overpriced listing that never sold. The default
  `min_median_qty` of 3 filters most of these out. Check `item <id>` before
  buying.
- **No sales data.** The game doesn't tell addons that a listing sold.
  ForeverForge's `sells/day` counts listings that disappeared, which
  includes cancellations and expiries, so treat it as a rough demand
  signal. The exception is your own sales, in `my_sales`.
- **Random suffixes.** Each addon numbers random suffixes ("of the Bear")
  its own way: Auctionator `gr:9841:11` versus ForeverForge `9841:14312`.
  They are stored separately and never merged. Most suffixes show as
  `[suffix N]` because only a few names are known (`suffix_names`).

### AH cut and deposit

These are in `config.json` under `fees`.

| | faction AH | Blackwater (neutral) |
|---|---|---|
| cut on sale | 5% | 15% |
| deposit (2/8/24 h), share of vendor sell price | 5% / 20% / 60% | 25% / 100% / 300% |

The deposit is `floor(vendor price x qty x ratio)`, at least 1 copper, and
is refunded if the auction does not sell.

- The 5%/15% cut is from a measurement of 8,149 sales (wowfah.com).
- Auction lengths are 2, 8 and 24 hours. Your expired auctions came back
  exactly 2.0 h (deposit 5%) and 8.0 h (deposit 20%) after posting. The
  24 h length is inferred: the game reports a 60% deposit for the third
  length (ForeverForge measures it), which is 3x the 8 h rate.
- The faction 2 h and 8 h deposit ratios match 41 of your 42 recorded
  deposits. The one exception showed the 1 copper minimum.
- The Blackwater deposit ratios come from a guide and have not been
  checked against your own posts yet.

Vendor prices come from TradeSkillMaster's item cache, which covers 7,362
items. Items without a vendor price show "no vendor price: deposit not
counted".

## Dashboard

```
python ah_dashboard.py --open
```

This writes `dashboard/wow_ah_dashboard.html`: one self-contained page (about 10 MB) with no web
requests, so it works offline. The ingest rebuilds it whenever new prices come in
(`dashboard_after_ingest` and `dashboard_file` in `config.json`), so the scheduled task keeps it
current: just reload the page. It holds item prices only, but keep it local all the same
(`dashboard/` is git-ignored).

- **Filters** in one row: auction house, min days, min median price (`5s`, `1g20s`), min median
  quantity, seen within N days, auction length (for the deposit).
- **Price chart** for the selected item: the daily low as a line, the day's low-to-high range as a
  pale band, the "median before" reference line, a faint line across days with no scan, and a log
  scale for items whose price swings a lot (picked automatically, toggle it). Hover or use the
  arrow keys for date, low, high, quantity and source. Below it, quantity listed per day, and a
  table view.
- **Buy-low table**: same logic as `ah_report.py buylow`, sorted by profit per unit by default
  (resale at the median, after the AH cut and deposit). Click a column to sort, click a row to
  chart it. Sorting by "Below" puts cheap junk that crashed from a few gold to 1s on top.
- **Search** any item with prices, by name or item ID.
- **Scan coverage**: items priced per day, to see gaps in your scans.
- **Weekly cycles** tab: materials and consumables (cloth, leather, metal & stone, herbs, potions,
  elixirs, flasks by default; elemental, enchanting, gems, meat, food, bandages, scrolls as extra
  chips). Categories are the AH's own, from the class/subclass in TradeSkillMaster's item cache
  (`cycles.categories` in `config.json`). For each item:
  - a weekday heatmap: that weekday's low divided by the median low of the days around it (within
    3 days, else 7), median over the weeks seen. Dividing by the surrounding week keeps a slow
    trend from looking like a weekday effect. Blue = cheaper than usual, red = dearer; striped =
    seen on fewer weeks than the minimum.
  - buy day, sell day, swing, and flip profit per unit (bought at the 14-day usual price on the buy
    day, sold on the sell day, after cut and deposit).
  - set the raid reset day to mark that column and start the week there.
  - the item panel adds a weekday chart (each week as a dot) and ForeverForge's hour-of-day price
    (your PC's local time, last 14 days).

  The board is only as good as the scan history. On 2026-12-07 there were full scans on 10 days:
  2 Tuesdays, 2 Wednesdays, 2 Thursdays and 1 of each other weekday. That is noise, and the page
  says so. Scan every day and patterns start to mean something after about 4 weeks per weekday.
- Light and dark follow the system; the Theme button overrides it.

## Database schema (`wow_ah.sqlite`)

Days are UTC days since 1970-01-01 (`date` is the same as `YYYY-MM-DD`).
Prices are copper per unit. History is never deleted. Re-ingesting the same
day keeps the lower low and the higher high, and takes avg/qty from whichever
copy saw more scans.

| Table | Key | What |
|---|---|---|
| `ah` | ah_id | canonical auction houses: `PvE-Horde`, `PvE-Neutral`, … (kind faction/neutral) |
| `ah_alias` | source, source_key | addon's own AH key -> ah_id (`PvE Horde`, `gm15-Horde`, …) |
| `price_daily` | source, ah_id, item_id, suffix, day | low, high, avg, qty, n_scans, own_low/own_high, has_own, has_shared |
| `price_snapshot` | source, ah_id, item_id, suffix, observed_at | min_buyout, going_rate, median, avg_price, qty, listings |
| `daily_best` | ah_id, item_id, suffix, day | one row per day, preferring ff > auctionator > cj (rebuilt each ingest) |
| `scan` | source, ah_id, scan_at, kind | full scans and tracked-item snapshots |
| `sell_flow` | ah_id, item_id, suffix, day | ForeverForge's disappearance-rate estimate |
| `hour_profile` | ah_id, item_id, suffix, hour | typical lowest price by local hour (ForeverForge) |
| `my_postings` | item_key, posted_at, price, qty | Auctionator posting history |
| `my_sales` | character, auction_id, sold_at | your actual sales (ForeverForge, last 50 per character) |
| `my_deposits` | character, auction_id | deposits you paid (ForeverForge) |
| `my_purchases` | kind, purchase_key, bought_at | what you paid at the AH or vendors (ForeverForge) |
| `items` | item_id | name (QuestieDB > TSM > old item links), vendor_sell, max_stack, quality |
| `suffix_names` | scheme, suffix | known ForeverForge suffix names |
| `source_file` | path | mtime, size, sha256, last snapshot of each file |
| `ingest_log`, `ingest_file` | ingest_id (, path) | every run and every file it read: status, row counts, errors |
| `settings` | key | config values the views read (synced on every run) |

Views (they work in any SQLite client, e.g. DB Browser for SQLite):

- `v_daily_best`: the source-preference logic behind `daily_best`.
- `v_daily_clean`: `daily_best` without prices above the outlier cap.
- `v_series`: history length, first and last day, and latest price per series.
- `v_buy_low`, `v_volatility`, `v_staleness`, `v_dow_index`: one per report.
- `v_item_history`: every source's day-by-day rows, with names.
- `v_current_price`: the latest snapshot per source.
- `v_last_full_scan`: the time of the latest full scan per AH and source.

## Data sources and what each field means

These were worked out from the real files and from each addon's own Lua
source.

- **ForeverForge Auction** (`ForeverForge_Auction.lua`, the best source).
  The price book is packed: base64, then raw deflate, then CBOR, and split
  into pieces `{p = path, d = data}` that are merged back at their path.
  - It keeps one book per realm group and faction, plus one for neutral
    AHs.
  - Each day is `[low, high, sum, count, qtySum, qtyCount, own, shared,
    ownLow, ownHigh]`. low and high are the lowest and highest "going rate"
    of the day, where the going rate is the average of the cheapest ~15% of
    listings.
  - `shared` marks days that include prices other players shared. Reports
    use your own low and high where they exist.
  - The per-character files hold `sold` (your sales) and `ownedPrices`
    (your deposits).
- **Auctionator** (`Auctionator.lua`). The price database is CBOR chunks
  stored in Lua strings. For each item: `h`/`l` are the day's highest and
  lowest minimum buyout, `a` is the quantity listed, and `m` is the latest
  minimum buyout. Days count from 2020-01-01; add 18262 to convert.
- **Crafter's Journal** (`CraftersJournal.lua`). It holds the latest full
  scan (min, median, average price, listings, quantity), snapshots of
  tracked items in the form `";id:min:auctions:median:units"`, and 3 days of
  daily prices. Items have no suffix.
- **Names:** QuestieDB's `.toc` (`## X-Item-<id>-S: <base64 CBOR>`, where
  field 1 is the name). It names 99.8% of the items you trade.
- **Vendor prices:** `TSMItemInfoDB.data` (base64, then deflate, then CBOR,
  15 fields per item).

Not ingested:
- ForeverForge's `prices` table: it has no faction, so it can't be tied to
  one AH.
- TSM's price data: TSM is disabled.
- Auctioneer's 11-12 scan image (`Auc-ScanData.lua`): only its item names
  are used. It could be backfilled as one extra day.

## Adding another addon as a data source

1. Inspect the file. `lua_sv.parse_savedvariables(bytes)` returns nested
   dicts with byte strings, and packed strings usually decode with
   `base64` + `zlib.decompress(raw, -15)` + `cbor_decode`.
2. Write an `extract_<addon>(buf)` in `ah_sources.py` that returns a `Batch`
   filled with `daily` / `snapshots` / … rows. Use a new `source` name and
   the addon's own AH key; days are UTC days since 1970.
3. Add `(kind, glob)` to `SOURCES` in `ah_ingest.py` and a branch in
   `extract()`.
4. If its AH keys look different, map them in `config.json` under
   `ah_aliases`. To use it in reports, give it a priority in `v_daily_best`
   (`ah_db.py`).
5. Add a test to `tests/test_core.py`, then run `python ah_ingest.py --force`.

## Snapshots and tests

Each ingest saves every changed file, gzipped, under
`snapshots/<run time>/`. That's about 7 MB per `/reload` that changed the
auction files (most of it ForeverForge's 5.7 MB, which is already
compressed), so roughly 2-3 GB a year at one reload a day. They are never
deleted automatically; prune old folders yourself if space matters, because
the database is the durable copy.

```powershell
python -m unittest discover -s tests -v
```
