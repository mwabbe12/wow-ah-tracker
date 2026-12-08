"""SQLite schema, views and write helpers for the auction house database.

History is never deleted. Re-ingesting a day merges with what is stored:
the lower low and higher high win, and avg/qty come from whichever copy
saw more scans.
"""
import json
import re
import sqlite3
import time

from ah_common import unix_day_to_date
from ah_sources import NAME_PRIORITY

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Config values the views read (synced from config.json on every run).
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value);

CREATE TABLE IF NOT EXISTS ah (
    ah_id       INTEGER PRIMARY KEY,
    ah_key      TEXT NOT NULL UNIQUE,      -- canonical, e.g. 'PvE-Horde'
    realm_group TEXT,
    faction     TEXT,
    kind        TEXT NOT NULL              -- 'faction' or 'neutral'
);

CREATE TABLE IF NOT EXISTS ah_alias (
    source     TEXT NOT NULL,
    source_key TEXT NOT NULL,              -- the addon's own AH key
    ah_id      INTEGER NOT NULL REFERENCES ah(ah_id),
    PRIMARY KEY (source, source_key)
);

CREATE TABLE IF NOT EXISTS items (
    item_id       INTEGER PRIMARY KEY,
    name          TEXT,
    name_source   TEXT,
    name_priority INTEGER,
    vendor_sell   INTEGER,                 -- copper per unit, from TSM's item cache
    max_stack     INTEGER,
    quality       INTEGER,
    item_class    INTEGER,
    item_level    INTEGER,
    updated_at    INTEGER,
    item_subclass INTEGER                  -- with item_class: AH category (7/5 cloth, 0/1 potion...)
);

CREATE TABLE IF NOT EXISTS suffix_names (
    scheme TEXT NOT NULL,                  -- 'ff' (Auctionator uses other numbers)
    suffix INTEGER NOT NULL,
    name   TEXT,
    PRIMARY KEY (scheme, suffix)
);

-- One row per source, AH, item, suffix and UTC day (days since 1970-01-01).
CREATE TABLE IF NOT EXISTS price_daily (
    source      TEXT NOT NULL,             -- 'ff', 'auctionator', 'cj'
    ah_id       INTEGER NOT NULL,
    item_id     INTEGER NOT NULL,
    suffix      INTEGER NOT NULL DEFAULT 0,  -- 0 = none; numbering is per source
    day         INTEGER NOT NULL,
    date        TEXT NOT NULL,
    low         INTEGER,                   -- copper per unit
    high        INTEGER,
    avg         INTEGER,
    qty         INTEGER,                   -- units listed (avg over the day's scans)
    n_scans     INTEGER,
    own_low     INTEGER,                   -- ff: from your own scans only
    own_high    INTEGER,
    has_own     INTEGER NOT NULL DEFAULT 1,
    has_shared  INTEGER NOT NULL DEFAULT 0,  -- ff: other players' shared prices included
    first_ingest INTEGER,
    last_ingest  INTEGER,
    PRIMARY KEY (source, ah_id, item_id, suffix, day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS price_daily_series ON price_daily(ah_id, item_id, suffix, day);
CREATE INDEX IF NOT EXISTS price_daily_day ON price_daily(day);

CREATE TABLE IF NOT EXISTS price_snapshot (
    source      TEXT NOT NULL,
    ah_id       INTEGER NOT NULL,
    item_id     INTEGER NOT NULL,
    suffix      INTEGER NOT NULL DEFAULT 0,
    observed_at INTEGER NOT NULL,          -- unix seconds (auctionator: start of its day)
    min_buyout  INTEGER,
    going_rate  INTEGER,                   -- ff: avg of cheapest ~15%
    median      INTEGER,
    avg_price   INTEGER,
    qty         INTEGER,
    listings    INTEGER,
    ingest_id   INTEGER,
    PRIMARY KEY (source, ah_id, item_id, suffix, observed_at)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS price_snapshot_series ON price_snapshot(ah_id, item_id, suffix, observed_at);

CREATE TABLE IF NOT EXISTS scan (
    source   TEXT NOT NULL,
    ah_id    INTEGER NOT NULL,
    scan_at  INTEGER NOT NULL,
    kind     TEXT NOT NULL,                -- 'full' or 'tracked'
    items    INTEGER,
    auctions INTEGER,
    PRIMARY KEY (source, ah_id, scan_at, kind)
);

CREATE TABLE IF NOT EXISTS sell_flow (     -- ForeverForge's "what sells" estimate
    ah_id INTEGER NOT NULL, item_id INTEGER NOT NULL, suffix INTEGER NOT NULL, day INTEGER NOT NULL,
    weight REAL, weighted_share REAL, comparisons INTEGER,
    PRIMARY KEY (ah_id, item_id, suffix, day)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS hour_profile (  -- typical lowest price by local hour (ff)
    ah_id INTEGER NOT NULL, item_id INTEGER NOT NULL, suffix INTEGER NOT NULL, hour INTEGER NOT NULL,
    avg_low INTEGER, samples REAL, as_of INTEGER,
    PRIMARY KEY (ah_id, item_id, suffix, hour)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS my_postings (   -- Auctionator posting history (no AH key)
    item_key TEXT NOT NULL, item_id INTEGER, suffix INTEGER,
    posted_at INTEGER NOT NULL, price INTEGER NOT NULL, qty INTEGER NOT NULL,
    PRIMARY KEY (item_key, posted_at, price, qty)
);

CREATE TABLE IF NOT EXISTS my_sales (      -- ForeverForge per-character 'sold'
    character TEXT NOT NULL, auction_id INTEGER NOT NULL, sold_at INTEGER NOT NULL,
    item_id INTEGER, name TEXT, qty INTEGER, unit_price INTEGER,
    qty_guess INTEGER, commodity INTEGER,
    PRIMARY KEY (character, auction_id, sold_at)
);

CREATE TABLE IF NOT EXISTS my_deposits (   -- ForeverForge per-character 'ownedPrices'
    character TEXT NOT NULL, auction_id INTEGER NOT NULL, posted_at INTEGER,
    item_id INTEGER, name TEXT, qty INTEGER, unit_price INTEGER,
    deposit INTEGER, deposit_qty INTEGER, commodity INTEGER,
    PRIMARY KEY (character, auction_id)
);

CREATE TABLE IF NOT EXISTS my_purchases (  -- ForeverForge 'paid' (AH and vendor buys)
    kind TEXT NOT NULL, purchase_key TEXT NOT NULL, bought_at INTEGER NOT NULL,
    item_id INTEGER, source TEXT, each_price INTEGER, qty INTEGER, character TEXT,
    PRIMARY KEY (kind, purchase_key, bought_at)
);

CREATE TABLE IF NOT EXISTS source_file (
    path TEXT PRIMARY KEY, kind TEXT, mtime_ns INTEGER, size INTEGER, sha256 TEXT,
    last_ingest INTEGER, last_snapshot TEXT, last_status TEXT
);

CREATE TABLE IF NOT EXISTS ingest_log (
    ingest_id INTEGER PRIMARY KEY, started_at INTEGER, finished_at INTEGER,
    status TEXT, files_seen INTEGER, files_ingested INTEGER, message TEXT
);

CREATE TABLE IF NOT EXISTS ingest_file (
    ingest_id INTEGER NOT NULL, path TEXT NOT NULL, kind TEXT, status TEXT,
    rows TEXT, seconds REAL, error TEXT,
    PRIMARY KEY (ingest_id, path)
);
"""

# Views. They read thresholds from the settings table, so they give the same
# answers in any SQLite client as they do in ah_report.py.
VIEWS = {
"v_daily_best": """
-- One price per AH, item, suffix and day, preferring ForeverForge, then
-- Auctionator, then CraftersJournal. Suffix numbers differ between addons, so
-- Auctionator's suffixed rows are used only for items ForeverForge has no
-- suffixed data for, and CraftersJournal (no suffixes) only for items that
-- have no suffix anywhere. low/high are from your own scans where known.
WITH cand AS (
  SELECT p.*, CASE p.source WHEN 'ff' THEN 1 WHEN 'auctionator' THEN 2 ELSE 3 END AS prio
  FROM price_daily p
  WHERE p.source = 'ff'
     OR (p.source = 'auctionator' AND (p.suffix = 0 OR NOT EXISTS (
            SELECT 1 FROM price_daily f WHERE f.source = 'ff' AND f.ah_id = p.ah_id
              AND f.item_id = p.item_id AND f.suffix <> 0)))
     OR (p.source = 'cj' AND NOT EXISTS (
            SELECT 1 FROM price_daily g WHERE g.ah_id = p.ah_id AND g.item_id = p.item_id AND g.suffix <> 0))
), ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY ah_id, item_id, suffix, day ORDER BY prio) AS rn FROM cand
)
SELECT ah_id, item_id, suffix, day, date, source,
       COALESCE(own_low, low) AS low,
       COALESCE(own_high, high, own_low, low) AS high,
       avg, qty, n_scans, has_own, has_shared
FROM ranked WHERE rn = 1
""",
"v_daily_clean": """
-- v_daily_best without prices above the outlier cap (settings.outlier_cap_copper).
SELECT b.ah_id, b.item_id, b.suffix, b.day, b.date, b.source, b.low,
       CASE WHEN b.high <= s.cap THEN b.high END AS high, b.avg, b.qty, b.n_scans
FROM daily_best b, (SELECT CAST(value AS INTEGER) AS cap FROM settings WHERE key = 'outlier_cap_copper') s
WHERE b.low > 0 AND b.low <= s.cap
""",
"v_series": """
-- Per AH/item/suffix: how much history, first and last day, latest price.
SELECT ah_id, item_id, suffix, n_days, first_day, last_day,
       date(first_day * 86400, 'unixepoch') AS first_date, date AS last_date,
       low AS last_low, high AS last_high, qty AS last_qty, source AS last_source
FROM (SELECT *, COUNT(*) OVER s AS n_days, MIN(day) OVER s AS first_day, MAX(day) OVER s AS last_day
      FROM v_daily_clean WINDOW s AS (PARTITION BY ah_id, item_id, suffix))
WHERE day = last_day
""",
"v_buy_low": """
-- Latest day's low against the median low of all earlier days. One pass with
-- window functions (no self-joins), so filtering by ah_id stays fast.
WITH c AS (
  SELECT ah_id, item_id, suffix, day, date, source, low, qty,
         MAX(day) OVER s AS last_day, COUNT(*) OVER s AS n_days, COUNT(qty) OVER s AS n_qty
  FROM v_daily_clean WINDOW s AS (PARTITION BY ah_id, item_id, suffix)
), r AS (
  SELECT *,
         ROW_NUMBER() OVER (PARTITION BY ah_id, item_id, suffix, day < last_day ORDER BY low) AS rn_low,
         ROW_NUMBER() OVER (PARTITION BY ah_id, item_id, suffix, qty IS NULL ORDER BY qty) AS rn_qty
  FROM c
), g AS (
  SELECT ah_id, item_id, suffix,
         MAX(last_day) AS latest_day,
         MAX(CASE WHEN day = last_day THEN date END) AS latest_date,
         MAX(CASE WHEN day = last_day THEN source END) AS source,
         MAX(CASE WHEN day = last_day THEN low END) AS latest_low,
         MAX(CASE WHEN day = last_day THEN qty END) AS latest_qty,
         MAX(n_days) AS n_days, MAX(n_days) - 1 AS n_prior,
         -- earlier days number n_days - 1; their median ranks are n_days/2 and (n_days+1)/2
         AVG(CASE WHEN day < last_day AND rn_low IN (n_days / 2, (n_days + 1) / 2) THEN low END) AS median_prior,
         AVG(CASE WHEN qty IS NOT NULL AND rn_qty IN ((n_qty + 1) / 2, (n_qty + 2) / 2) THEN qty END) AS median_qty
  FROM r GROUP BY ah_id, item_id, suffix
)
SELECT ah_id, item_id, suffix, latest_day, latest_date, source, latest_low, latest_qty, n_days,
       median_prior, n_prior, ROUND(100.0 * (median_prior - latest_low) / median_prior, 1) AS pct_below,
       median_qty
FROM g WHERE n_prior >= 1
""",
"v_volatility": """
-- Per series: robust spread and dispersion plus the classic CV.
--   median_spread = median over days of (high - low) / low
--   qcd = (P75 - P25) / median of the daily low (quartile dispersion; robust)
--   cv  = std dev / mean of the daily low (sensitive to outliers)
-- Percentiles are nearest-rank.
WITH r AS (
  SELECT ah_id, item_id, suffix, low, qty,
         CASE WHEN high IS NOT NULL THEN (high - low) * 1.0 / low END AS spread,
         ROW_NUMBER() OVER (PARTITION BY ah_id, item_id, suffix ORDER BY low) AS rn_low,
         ROW_NUMBER() OVER (PARTITION BY ah_id, item_id, suffix, high IS NULL
                            ORDER BY (high - low) * 1.0 / low) AS rn_sp,
         COUNT(*) OVER (PARTITION BY ah_id, item_id, suffix) AS n,
         COUNT(high) OVER (PARTITION BY ah_id, item_id, suffix) AS n_sp
  FROM v_daily_clean
)
SELECT ah_id, item_id, suffix, MAX(n) AS n_days,
       AVG(CASE WHEN rn_low IN ((n + 1) / 2, (n + 2) / 2) THEN low END) AS median_low,
       AVG(low) AS mean_low,
       MAX(CASE WHEN rn_low = (n + 3) / 4 THEN low END) AS p25_low,
       MAX(CASE WHEN rn_low = (3 * n + 3) / 4 THEN low END) AS p75_low,
       (MAX(CASE WHEN rn_low = (3 * n + 3) / 4 THEN low END) - MAX(CASE WHEN rn_low = (n + 3) / 4 THEN low END)) * 1.0
         / AVG(CASE WHEN rn_low IN ((n + 1) / 2, (n + 2) / 2) THEN low END) AS qcd,
       AVG(CASE WHEN spread IS NOT NULL AND rn_sp IN ((n_sp + 1) / 2, (n_sp + 2) / 2) THEN spread END) AS median_spread,
       AVG(spread) AS avg_spread,
       CASE WHEN MAX(n) > 1 AND AVG(low) > 0
            THEN sqrt(MAX(AVG(low * 1.0 * low) - AVG(low) * AVG(low), 0)) / AVG(low) END AS cv,
       AVG(qty) AS mean_qty
FROM r GROUP BY ah_id, item_id, suffix
""",
"v_last_full_scan": """
SELECT ah_id, source, MAX(scan_at) AS scan_at FROM scan WHERE kind = 'full' GROUP BY ah_id, source
""",
"v_staleness": """
-- When each item was last seen, its history length and last price.
-- gone_now = 1: ForeverForge's latest full scan of that AH did not list it
-- (quantity dropped to zero). Built with UNION ALL + GROUP BY (no joins
-- between large derived tables) so it stays fast in any SQLite client.
WITH seen AS (
  SELECT ah_id, item_id, suffix, MAX(day) AS last_day FROM price_daily GROUP BY ah_id, item_id, suffix
), ff AS (
  SELECT ah_id, item_id, suffix, observed_at, qty, min_buyout FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY ah_id, item_id, suffix ORDER BY observed_at DESC) AS rn
    FROM price_snapshot WHERE source = 'ff') WHERE rn = 1
), u AS (
  SELECT ah_id, item_id, suffix, last_day, NULL AS ff_at, NULL AS qty, NULL AS mb, NULL AS n_days, NULL AS last_low FROM seen
  UNION ALL SELECT ah_id, item_id, suffix, NULL, observed_at, qty, min_buyout, NULL, NULL FROM ff
  UNION ALL SELECT ah_id, item_id, suffix, NULL, NULL, NULL, NULL, n_days, last_low FROM v_series
), g AS (
  SELECT ah_id, item_id, suffix, MAX(last_day) AS last_day, MAX(ff_at) AS last_ff_at, MAX(qty) AS last_qty,
         MAX(mb) AS last_min_buyout, MAX(n_days) AS n_days, MAX(last_low) AS last_low
  FROM u GROUP BY ah_id, item_id, suffix HAVING MAX(last_day) IS NOT NULL
), ls AS (
  SELECT ah_id, MAX(scan_at) AS scan_at FROM scan WHERE kind = 'full' AND source = 'ff' GROUP BY ah_id
)
SELECT g.ah_id, g.item_id, g.suffix, g.last_day,
       date(g.last_day * 86400, 'unixepoch') AS last_date,
       CAST(julianday('now') - julianday(date(g.last_day * 86400, 'unixepoch')) AS INTEGER) AS days_ago,
       g.last_ff_at, g.last_qty, g.last_min_buyout, g.n_days, g.last_low,
       ls.scan_at AS ff_latest_full_scan,
       CASE WHEN ls.scan_at IS NOT NULL AND g.last_ff_at IS NOT NULL AND g.last_ff_at < ls.scan_at
            THEN 1 ELSE 0 END AS gone_now
FROM g LEFT JOIN ls ON ls.ah_id = g.ah_id
""",
"v_dow_index": """
-- Day-of-week price index: each liquid series' daily low divided by its own
-- mean, averaged per weekday (0 = Sunday, UTC days). 1.00 = average day.
WITH liquid AS (
  SELECT ah_id, item_id, suffix, AVG(low) AS mean_low FROM v_daily_clean
  GROUP BY ah_id, item_id, suffix
  HAVING COUNT(*) >= (SELECT CAST(value AS INTEGER) FROM settings WHERE key = 'liquid_min_days')
)
SELECT c.ah_id, CAST(strftime('%w', c.date) AS INTEGER) AS weekday,
       AVG(c.low / l.mean_low) AS index_value, COUNT(*) AS n_points,
       COUNT(DISTINCT c.day) AS n_days, COUNT(DISTINCT c.item_id) AS n_items
FROM v_daily_clean c JOIN liquid l ON l.ah_id = c.ah_id AND l.item_id = c.item_id AND l.suffix = c.suffix
GROUP BY c.ah_id, weekday
""",
"v_item_history": """
-- Every stored day for every source, with names, for one-item lookups.
SELECT p.source, a.ah_key, p.ah_id, p.item_id, i.name, p.suffix, p.day, p.date,
       CAST(strftime('%w', p.date) AS INTEGER) AS weekday,
       p.low, p.high, p.avg, p.qty, p.n_scans, p.own_low, p.own_high, p.has_own, p.has_shared
FROM price_daily p JOIN ah a ON a.ah_id = p.ah_id LEFT JOIN items i ON i.item_id = p.item_id
""",
"v_current_price": """
-- Latest snapshot per source, AH, item and suffix.
SELECT s.* FROM price_snapshot s
JOIN (SELECT source, ah_id, item_id, suffix, MAX(observed_at) AS at FROM price_snapshot
      GROUP BY source, ah_id, item_id, suffix) m
  ON m.source = s.source AND m.ah_id = s.ah_id AND m.item_id = s.item_id
 AND m.suffix = s.suffix AND m.at = s.observed_at
""",
}

# daily_best is a table rebuilt from v_daily_best after each ingest (the
# view's source preference is too slow to recompute in every report).
DAILY_BEST_TABLE = """
CREATE TABLE IF NOT EXISTS daily_best (
    ah_id INTEGER NOT NULL, item_id INTEGER NOT NULL, suffix INTEGER NOT NULL, day INTEGER NOT NULL,
    date TEXT, source TEXT, low INTEGER, high INTEGER, avg INTEGER, qty INTEGER, n_scans INTEGER,
    has_own INTEGER, has_shared INTEGER,
    PRIMARY KEY (ah_id, item_id, suffix, day)
) WITHOUT ROWID;
"""


def connect(path):
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.row_factory = sqlite3.Row
    return con


def init_db(con):
    con.executescript(SCHEMA)
    con.executescript(DAILY_BEST_TABLE)
    # Columns added after the first release: add them to an existing database.
    have = {r[1] for r in con.execute("PRAGMA table_info(items)")}
    if "item_subclass" not in have:
        con.execute("ALTER TABLE items ADD COLUMN item_subclass INTEGER")
    for name, sql in VIEWS.items():
        con.execute(f"DROP VIEW IF EXISTS {name}")
        con.execute(f"CREATE VIEW {name} AS {sql}")
    con.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    con.commit()


def sync_settings(con, cfg):
    rep = cfg.get("reports", {})
    vals = {"outlier_cap_copper": cfg.get("outlier_cap_copper", 100000000),
            "liquid_min_days": rep.get("liquid_min_days", 4)}
    con.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)", vals.items())
    con.commit()


def rebuild_daily_best(con):
    con.execute("DELETE FROM daily_best")
    con.execute("INSERT INTO daily_best SELECT ah_id, item_id, suffix, day, date, source, low, high,"
                " avg, qty, n_scans, has_own, has_shared FROM v_daily_best")


# ---------------------------------------------------------------- AH keys

_GM = re.compile(r"^gm\d+-(\w+)$")


def canonical_ah(source, source_key, cfg):
    """Map an addon's AH key to the canonical 'RealmGroup-Faction' key."""
    aliases = cfg.get("ah_aliases", {}).get(source, {})
    if source_key in aliases:
        return aliases[source_key]
    m = _GM.match(source_key)
    if m:
        return f"{cfg.get('realm_group', 'PvE')}-{m.group(1)}"
    return source_key.replace(" ", "-")


def resolve_ah(con, source, source_key, cfg, cache):
    if isinstance(source_key, bytes):
        source_key = source_key.decode("utf-8", "replace")
    ck = (source, source_key)
    if ck in cache:
        return cache[ck]
    row = con.execute("SELECT ah_id FROM ah_alias WHERE source=? AND source_key=?", ck).fetchone()
    if row:
        cache[ck] = row[0]
        return row[0]
    key = canonical_ah(source, source_key, cfg)
    row = con.execute("SELECT ah_id FROM ah WHERE ah_key=?", (key,)).fetchone()
    if row:
        ah_id = row[0]
    else:
        group, _, faction = key.rpartition("-")
        kind = "neutral" if faction.lower() == "neutral" else "faction"
        ah_id = con.execute("INSERT INTO ah (ah_key, realm_group, faction, kind) VALUES (?,?,?,?)",
                            (key, group or None, faction or None, kind)).lastrowid
    con.execute("INSERT INTO ah_alias VALUES (?,?,?)", (source, source_key, ah_id))
    cache[ck] = ah_id
    return ah_id


# ---------------------------------------------------------------- writers

_UPSERT_DAILY = """
INSERT INTO price_daily (source, ah_id, item_id, suffix, day, date, low, high, avg, qty, n_scans,
                         own_low, own_high, has_own, has_shared, first_ingest, last_ingest)
VALUES (:source, :ah_id, :item_id, :suffix, :day, :date, :low, :high, :avg, :qty, :n_scans,
        :own_low, :own_high, :has_own, :has_shared, :ingest_id, :ingest_id)
ON CONFLICT (source, ah_id, item_id, suffix, day) DO UPDATE SET
    low  = CASE WHEN excluded.low IS NULL THEN low WHEN low IS NULL THEN excluded.low
                ELSE MIN(low, excluded.low) END,
    high = CASE WHEN excluded.high IS NULL THEN high WHEN high IS NULL THEN excluded.high
                ELSE MAX(high, excluded.high) END,
    own_low  = CASE WHEN excluded.own_low IS NULL THEN own_low WHEN own_low IS NULL THEN excluded.own_low
                    ELSE MIN(own_low, excluded.own_low) END,
    own_high = CASE WHEN excluded.own_high IS NULL THEN own_high WHEN own_high IS NULL THEN excluded.own_high
                    ELSE MAX(own_high, excluded.own_high) END,
    avg = CASE WHEN excluded.avg IS NOT NULL AND COALESCE(excluded.n_scans, 0) >= COALESCE(n_scans, 0)
               THEN excluded.avg ELSE avg END,
    qty = CASE WHEN excluded.qty IS NOT NULL AND COALESCE(excluded.n_scans, 0) >= COALESCE(n_scans, 0)
               THEN excluded.qty ELSE qty END,
    n_scans = MAX(COALESCE(n_scans, 0), COALESCE(excluded.n_scans, 0)),
    has_own = MAX(has_own, excluded.has_own),
    has_shared = MAX(has_shared, excluded.has_shared),
    last_ingest = excluded.last_ingest
"""


def write_batch(con, batch, cfg, ingest_id, ah_cache):
    """Write one file's Batch. Caller owns the transaction."""
    def ah(r):
        return resolve_ah(con, r["source"] if "source" in r else "ff", r["ah"], cfg, ah_cache)

    rows = []
    for r in batch.daily:
        r = dict(r, ah_id=ah(r), date=unix_day_to_date(r["day"]), ingest_id=ingest_id)
        rows.append(r)
    con.executemany(_UPSERT_DAILY, rows)

    con.executemany(
        "INSERT OR REPLACE INTO price_snapshot VALUES (:source,:ah_id,:item_id,:suffix,:observed_at,"
        ":min_buyout,:going_rate,:median,:avg_price,:qty,:listings,:ingest_id)",
        [dict(r, ah_id=ah(r), ingest_id=ingest_id) for r in batch.snapshots])
    con.executemany(
        "INSERT OR REPLACE INTO scan VALUES (:source,:ah_id,:scan_at,:kind,:items,:auctions)",
        [dict(r, ah_id=ah(r)) for r in batch.scans])
    con.executemany(
        """INSERT INTO sell_flow VALUES (:ah_id,:item_id,:suffix,:day,:weight,:weighted_share,:comparisons)
           ON CONFLICT (ah_id,item_id,suffix,day) DO UPDATE SET
             weight=excluded.weight, weighted_share=excluded.weighted_share, comparisons=excluded.comparisons
           WHERE COALESCE(excluded.comparisons,0) >= COALESCE(comparisons,0)""",
        [dict(r, ah_id=resolve_ah(con, "ff", r["ah"], cfg, ah_cache)) for r in batch.flows])
    con.executemany(
        "INSERT OR REPLACE INTO hour_profile VALUES (:ah_id,:item_id,:suffix,:hour,:avg_low,:samples,:as_of)",
        [dict(r, ah_id=resolve_ah(con, "ff", r["ah"], cfg, ah_cache)) for r in batch.hours])
    con.executemany(
        "INSERT OR IGNORE INTO my_postings VALUES (:item_key,:item_id,:suffix,:posted_at,:price,:qty)",
        [r for r in batch.postings if r["posted_at"] and r["price"] is not None and r["qty"] is not None])
    con.executemany(
        "INSERT OR REPLACE INTO my_sales VALUES (:character,:auction_id,:sold_at,:item_id,:name,:qty,"
        ":unit_price,:qty_guess,:commodity)", batch.sales)
    con.executemany(
        """INSERT INTO my_deposits VALUES (:character,:auction_id,:posted_at,:item_id,:name,:qty,
               :unit_price,:deposit,:deposit_qty,:commodity)
           ON CONFLICT (character, auction_id) DO UPDATE SET
             posted_at=COALESCE(excluded.posted_at, posted_at), qty=COALESCE(excluded.qty, qty),
             unit_price=COALESCE(excluded.unit_price, unit_price),
             deposit=COALESCE(excluded.deposit, deposit), deposit_qty=COALESCE(excluded.deposit_qty, deposit_qty)""",
        [r for r in batch.deposits if r["auction_id"] is not None])
    con.executemany(
        "INSERT OR REPLACE INTO my_purchases VALUES (:kind,:purchase_key,:bought_at,:item_id,:source,"
        ":each_price,:qty,:character)", [r for r in batch.purchases if r["bought_at"]])
    con.executemany("INSERT OR REPLACE INTO suffix_names VALUES (:scheme,:suffix,:name)", batch.suffix_names)
    write_items(con, batch.items)


def write_items(con, items):
    now = int(time.time())
    rows = []
    for r in items:
        rows.append(dict(item_id=r["item_id"], name=r.get("name"), name_source=r.get("name_source"),
                         prio=NAME_PRIORITY.get(r.get("name_source"), 9),
                         vendor_sell=r.get("vendor_sell"), max_stack=r.get("max_stack"),
                         quality=r.get("quality"), item_class=r.get("item_class"),
                         item_level=r.get("item_level"), item_subclass=r.get("item_subclass"), now=now))
    con.executemany(
        """INSERT INTO items (item_id, name, name_source, name_priority, vendor_sell, max_stack, quality,
                              item_class, item_level, updated_at, item_subclass)
           VALUES (:item_id,:name,:name_source,:prio,:vendor_sell,:max_stack,:quality,
                   :item_class,:item_level,:now,:item_subclass)
           ON CONFLICT (item_id) DO UPDATE SET
             name = CASE WHEN excluded.name IS NOT NULL AND (name IS NULL OR excluded.name_priority <= name_priority)
                         THEN excluded.name ELSE name END,
             name_source = CASE WHEN excluded.name IS NOT NULL AND (name IS NULL OR excluded.name_priority <= name_priority)
                         THEN excluded.name_source ELSE name_source END,
             name_priority = CASE WHEN excluded.name IS NOT NULL AND (name IS NULL OR excluded.name_priority <= name_priority)
                         THEN excluded.name_priority ELSE name_priority END,
             vendor_sell = COALESCE(excluded.vendor_sell, vendor_sell),
             max_stack = COALESCE(excluded.max_stack, max_stack),
             quality = COALESCE(excluded.quality, quality),
             item_class = COALESCE(excluded.item_class, item_class),
             item_level = COALESCE(excluded.item_level, item_level),
             item_subclass = COALESCE(excluded.item_subclass, item_subclass),
             updated_at = excluded.updated_at""", rows)


def counts_json(batch):
    return json.dumps(batch.counts())
