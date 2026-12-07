"""Terminal reports on wow_ah.sqlite.

  python ah_report.py buylow      [--min-days N] [--min-median 5s] [--max-age D] [--top N]
  python ah_report.py volatility  [--sort qcd|spread|cv]
  python ah_report.py margin      --item 2840 [--buy 1s] [--sell 2s] [--qty 20] [--duration 24]
  python ah_report.py margin      (no --item: margin for the buy-low list)
  python ah_report.py stale       [--days N]  (default: items gone from the latest full scan)
  python ah_report.py dow
  python ah_report.py item 2840 | item "copper bar"  [--suffix N] [--source ff]
  python ah_report.py status

Every report takes --ah KEY (default from config), --csv and --out FILE.
Money is shown as gold/silver/copper; CSV columns are in copper.
"""
import argparse
import csv
import math
import sqlite3
import sys
import time

import ah_db
from ah_common import load_config, money, parse_money, unix_day_to_date

WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


# ------------------------------------------------------------------ output

class Out:
    def __init__(self, args):
        self.csv = args.csv
        self.fh = open(args.out, "w", newline="", encoding="utf-8") if args.out else sys.stdout

    def note(self, text):
        if not self.csv:
            print(text, file=self.fh)

    def table(self, cols, rows):
        """cols: list of (header, key, kind) with kind in text/money/int/pct/float."""
        if self.csv:
            w = csv.writer(self.fh)
            w.writerow([h for h, _, _ in cols])
            for r in rows:
                w.writerow([r.get(k) for _, k, _ in cols])
            return
        if not rows:
            print("(nothing matched)", file=self.fh)
            return
        fmt = {"money": lambda v: "" if v is None else money(v), "int": lambda v: "" if v is None else f"{int(round(v)):,}",
               "pct": lambda v: "" if v is None else f"{v:.1f}%",
               "float": lambda v: "" if v is None else f"{v:.2f}",
               "text": lambda v: "" if v is None else str(v)}
        cells = [[fmt[kind](r.get(k)) for _, k, kind in cols] for r in rows]
        widths = [max(len(h), *(len(c[i]) for c in cells)) for i, (h, _, _) in enumerate(cols)]
        widths = [min(w, 64) for w in widths]
        right = [kind != "text" for _, _, kind in cols]

        def line(vals):
            return "  ".join((v[:w].rjust(w) if r else v[:w].ljust(w))
                             for v, w, r in zip(vals, widths, right))
        print(line([h for h, _, _ in cols]), file=self.fh)
        print("  ".join("-" * w for w in widths), file=self.fh)
        for c in cells:
            print(line(c), file=self.fh)


# ------------------------------------------------------------------ helpers

class Ctx:
    def __init__(self, args, cfg):
        self.cfg, self.args = cfg, args
        self.con = ah_db.connect(cfg["database"])
        ah_db.init_db(self.con)          # keeps views current
        ah_db.sync_settings(self.con, cfg)
        if self.con.execute("SELECT COUNT(*) FROM daily_best").fetchone()[0] == 0 and \
                self.con.execute("SELECT COUNT(*) FROM price_daily").fetchone()[0]:
            ah_db.rebuild_daily_best(self.con)
            self.con.commit()
        self.rep = cfg.get("reports", {})
        key = args.ah or self.rep.get("default_ah", "PvE-Horde")
        row = self.con.execute("SELECT ah_id, kind FROM ah WHERE ah_key = ?", (key,)).fetchone()
        if not row:
            known = [r[0] for r in self.con.execute("SELECT ah_key FROM ah")]
            raise SystemExit(f"unknown auction house {key!r}; known: {', '.join(known) or 'none (run ah_ingest.py)'}")
        self.ah_key, self.ah_id, self.ah_kind = key, row[0], row[1]
        self.fees = cfg["fees"][self.ah_kind]
        self._suffix = {r[0]: r[1] for r in self.con.execute("SELECT suffix, name FROM suffix_names WHERE scheme='ff'")}

    def opt(self, name, default_key, conv=None):
        v = getattr(self.args, name, None)
        if v is None:
            v = self.rep.get(default_key)
        return conv(v) if conv and v is not None else v

    def name(self, item_id, suffix=0, source=None, name=None):
        if name is None:
            row = self.con.execute("SELECT name FROM items WHERE item_id=?", (item_id,)).fetchone()
            name = row[0] if row else None
        if not name:
            name = f"item {item_id} " + self.rep.get("item_link_template", "").format(id=item_id)
        if suffix:
            sname = self._suffix.get(suffix) if source != "auctionator" else None
            name += f" {sname}" if sname else (f" [suffix {suffix}" + (" (Auctionator)]" if source == "auctionator" else "]"))
        return name

    def deposit(self, item_id, qty, hours):
        row = self.con.execute("SELECT vendor_sell FROM items WHERE item_id=?", (item_id,)).fetchone()
        vendor = row[0] if row else None
        if vendor is None:
            return None
        ratio = self.fees["deposit_ratio"][str(hours)]
        return max(self.cfg["fees"].get("min_deposit_copper", 1), math.floor(vendor * qty * ratio))

    def sell_rate(self, item_id, suffix):
        r = self.con.execute(
            "SELECT SUM(weighted_share) / NULLIF(SUM(weight), 0), SUM(comparisons) FROM sell_flow "
            "WHERE ah_id=? AND item_id=? AND suffix=?", (self.ah_id, item_id, suffix)).fetchone()
        return (r[0], r[1]) if r and r[0] is not None else (None, 0)


def today():
    return int(time.time()) // 86400


# ------------------------------------------------------------------ reports

def buylow_rows(ctx):
    min_days = ctx.opt("min_days", "min_days", int)
    min_med = ctx.opt("min_median", "min_median_copper", parse_money)
    max_age = ctx.opt("max_age", "max_age_days", int)
    min_qty = ctx.opt("min_qty", "min_median_qty", float)
    top = ctx.opt("top", "top", int)
    order = {"pct": "b.pct_below", "profit": "(b.median_prior - b.latest_low)"}[getattr(ctx.args, "sort", None) or "pct"]
    rows = ctx.con.execute(
        f"""SELECT b.*, i.name FROM v_buy_low b LEFT JOIN items i ON i.item_id = b.item_id
           WHERE b.ah_id = ? AND b.n_days >= ? AND b.median_prior >= ? AND b.latest_day >= ?
             AND b.pct_below > 0 AND COALESCE(b.median_qty, 0) >= ?
           ORDER BY {order} DESC LIMIT ?""",
        (ctx.ah_id, min_days, min_med, today() - max_age, min_qty or 0, top)).fetchall()
    return [dict(r) for r in rows], (min_days, min_med, max_age, min_qty)


def rep_buylow(ctx, out):
    rows, (min_days, min_med, max_age, min_qty) = buylow_rows(ctx)
    hours = ctx.cfg["fees"]["default_duration_hours"]
    for r in rows:
        r["item"] = ctx.name(r["item_id"], r["suffix"], r["source"], r["name"])
        rate, n = ctx.sell_rate(r["item_id"], r["suffix"])
        r["sell_rate"] = rate * 100 if rate is not None else None
        dep = ctx.deposit(r["item_id"], 1, hours)
        r["profit"] = (r["median_prior"] * (1 - ctx.fees["cut"]) - (dep or 0) - r["latest_low"])
    out.note(f"Buy-low candidates on {ctx.ah_key}: latest day's low vs the median low of earlier days.")
    out.note(f"Filters: >= {min_days} days of history, earlier median >= {money(min_med)}, "
             f"seen in the last {max_age} days, median qty listed >= {min_qty:g}.\n"
             f"Profit = resell at that median after "
             f"{ctx.fees['cut']:.0%} cut and {hours}h deposit.\n")
    out.table([("item_id", "item_id", "int"), ("suffix", "suffix", "int"), ("item", "item", "text"),
               ("latest", "latest_date", "text"), ("latest_low", "latest_low", "money"),
               ("median_before", "median_prior", "money"), ("below", "pct_below", "pct"),
               ("profit/unit", "profit", "money"), ("med_qty", "median_qty", "int"),
               ("days", "n_days", "int"), ("sells/day", "sell_rate", "pct"), ("src", "source", "text")], rows)
    if rows:
        out.note("\nsells/day = ForeverForge's estimate of the share of cheap listings that disappear per day "
                 "(sold, cancelled or expired - a rough demand signal).")


def rep_volatility(ctx, out):
    min_days = ctx.opt("min_days", "min_days", int)
    min_med = ctx.opt("min_median", "min_median_copper", parse_money)
    min_qty = ctx.opt("min_qty", "min_median_qty", float) or 0
    order = {"qcd": "qcd", "spread": "median_spread", "cv": "cv"}[ctx.args.sort]
    rows = [dict(r) for r in ctx.con.execute(
        f"""SELECT v.*, i.name FROM v_volatility v LEFT JOIN items i ON i.item_id = v.item_id
            WHERE v.ah_id = ? AND v.n_days >= ? AND v.median_low >= ? AND COALESCE(v.mean_qty, 0) >= ?
            ORDER BY {order} DESC NULLS LAST LIMIT ?""",
        (ctx.ah_id, min_days, min_med, min_qty, ctx.opt("top", "top", int)))]
    for r in rows:
        r["item"] = ctx.name(r["item_id"], r["suffix"], None, r["name"])
        for k in ("median_spread", "avg_spread", "qcd", "cv"):
            r[k] = r[k] * 100 if r[k] is not None else None
    out.note(f"Spread and volatility on {ctx.ah_key} (>= {min_days} days, median low >= {money(min_med)}), "
             f"mean qty >= {min_qty:g}, sorted by {order}.")
    out.note("spread = (day high - day low) / day low.  quartile disp. = (P75 - P25) / median of the daily low "
             "(robust).  CV = std dev / mean (one silly listing inflates it).\n")
    out.table([("item_id", "item_id", "int"), ("suffix", "suffix", "int"), ("item", "item", "text"),
               ("days", "n_days", "int"), ("median_low", "median_low", "money"),
               ("P25", "p25_low", "money"), ("P75", "p75_low", "money"),
               ("quartile_disp", "qcd", "pct"), ("med_spread", "median_spread", "pct"),
               ("avg_spread", "avg_spread", "pct"), ("CV", "cv", "pct"), ("mean_qty", "mean_qty", "int")], rows)


def rep_margin(ctx, out):
    a = ctx.args
    hours = a.duration or ctx.cfg["fees"]["default_duration_hours"]
    if str(hours) not in ctx.fees["deposit_ratio"]:
        raise SystemExit(f"duration must be one of {', '.join(ctx.fees['deposit_ratio'])} hours")
    qty = a.qty or 1
    if a.item is None:
        rows, _ = buylow_rows(ctx)
        targets = [(r["item_id"], r["suffix"], r["latest_low"], r["median_prior"], r["name"], r["source"])
                   for r in rows]
    else:
        item_id = resolve_item(ctx, a.item)
        suffix = a.suffix or 0
        stats = ctx.con.execute("SELECT latest_low, median_prior FROM v_buy_low WHERE ah_id=? AND item_id=? "
                                "AND suffix=?", (ctx.ah_id, item_id, suffix)).fetchone()
        series = ctx.con.execute("SELECT last_low FROM v_series WHERE ah_id=? AND item_id=? AND suffix=?",
                                 (ctx.ah_id, item_id, suffix)).fetchone()
        buy = parse_money(a.buy) if a.buy else (stats["latest_low"] if stats else series[0] if series else None)
        sell = parse_money(a.sell) if a.sell else (stats["median_prior"] if stats else None)
        if buy is None or sell is None:
            raise SystemExit("not enough history for that item on this AH; give --buy and --sell")
        targets = [(item_id, suffix, buy, sell, None, None)]
    rows = []
    for item_id, suffix, buy, sell, name, src in targets:
        dep = ctx.deposit(item_id, qty, hours)
        net = sell * qty * (1 - ctx.fees["cut"])
        profit = net - (dep or 0) - buy * qty
        rows.append(dict(item_id=item_id, suffix=suffix, item=ctx.name(item_id, suffix, src, name), qty=qty,
                         buy=buy * qty, sell=sell * qty, cut=sell * qty * ctx.fees["cut"], deposit=dep,
                         profit=profit, roi=100 * profit / (buy * qty) if buy else None,
                         note="" if dep is not None else "no vendor price: deposit not counted"))
    out.note(f"Margin on {ctx.ah_key} ({ctx.ah_kind}): sell x qty x (1 - {ctx.fees['cut']:.0%} cut) - deposit "
             f"({hours}h, {ctx.fees['deposit_ratio'][str(hours)]:.0%} of vendor price, refunded only if it "
             f"doesn't sell) - buy x qty.\n")
    out.table([("item_id", "item_id", "int"), ("item", "item", "text"), ("qty", "qty", "int"),
               ("buy", "buy", "money"), ("sell", "sell", "money"), ("AH cut", "cut", "money"),
               ("deposit", "deposit", "money"), ("profit", "profit", "money"), ("ROI", "roi", "pct"),
               ("note", "note", "text")], rows)


def rep_stale(ctx, out):
    min_days = ctx.opt("min_days", "min_days", int)
    if ctx.args.days is not None:
        where, params = "st.days_ago >= ?", [ctx.args.days]
        title = f"Items not seen for {ctx.args.days}+ days"
    else:
        where, params = "st.gone_now = 1", []
        title = "Items missing from ForeverForge's latest full scan (quantity now zero)"
    rows = [dict(r) for r in ctx.con.execute(
        f"""SELECT st.*, i.name FROM v_staleness st LEFT JOIN items i ON i.item_id = st.item_id
            WHERE st.ah_id = ? AND {where} AND COALESCE(st.n_days, 0) >= ?
            ORDER BY st.n_days DESC, st.last_low DESC LIMIT ?""",
        [ctx.ah_id, *params, min_days, ctx.opt("top", "top", int)])]
    for r in rows:
        r["item"] = ctx.name(r["item_id"], r["suffix"], None, r["name"])
        r["last_ff"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last_ff_at"])) if r["last_ff_at"] else None
    scan = ctx.con.execute("SELECT scan_at FROM v_last_full_scan WHERE ah_id=? AND source='ff'", (ctx.ah_id,)).fetchone()
    out.note(f"{title} on {ctx.ah_key} (items with >= {min_days} days of history).")
    if scan and scan[0]:
        out.note(f"Latest ForeverForge full scan: {time.strftime('%Y-%m-%d %H:%M', time.localtime(scan[0]))}.\n")
    out.table([("item_id", "item_id", "int"), ("suffix", "suffix", "int"), ("item", "item", "text"),
               ("last_seen", "last_date", "text"), ("days_ago", "days_ago", "int"),
               ("last_ff_scan_seen", "last_ff", "text"), ("last_qty", "last_qty", "int"),
               ("last_low", "last_low", "money"), ("days", "n_days", "int")], rows)


def rep_dow(ctx, out):
    rows = [dict(r) for r in ctx.con.execute(
        "SELECT * FROM v_dow_index WHERE ah_id = ? ORDER BY weekday", (ctx.ah_id,))]
    for r in rows:
        r["day"] = WEEKDAYS[r["weekday"]]
    out.note(f"Day-of-week price index on {ctx.ah_key}: each liquid item's daily low / its own mean, "
             f"averaged per weekday (UTC). 1.00 = average; 0.95 = 5% cheaper.")
    out.note(f"Liquid = >= {ctx.rep.get('liquid_min_days')} days of history.")
    thin = [r["day"] for r in rows if r["n_days"] < 3]
    out.note("WARNING: this is noise until there are several weeks of regular scans. "
             + (f"Weekdays with fewer than 3 dates behind them: {', '.join(thin) or 'none'}. " if rows else "")
             + "Each date is one scan burst, so a weekday's value mostly reflects that one day.\n")
    out.table([("weekday", "day", "text"), ("index", "index_value", "float"), ("dates", "n_days", "int"),
               ("items", "n_items", "int"), ("points", "n_points", "int")], rows)


def resolve_item(ctx, text):
    if str(text).isdigit():
        return int(text)
    rows = ctx.con.execute(
        "SELECT i.item_id, i.name, COUNT(p.day) n FROM items i LEFT JOIN price_daily p ON p.item_id = i.item_id "
        "WHERE i.name LIKE ? GROUP BY i.item_id ORDER BY (LOWER(i.name) = LOWER(?)) DESC, n DESC LIMIT 10",
        (f"%{text}%", text)).fetchall()
    if not rows:
        raise SystemExit(f"no item named like {text!r}")
    if len(rows) > 1 and rows[0]["name"].lower() != str(text).lower():
        print("Several items match; using the first. Others:", file=sys.stderr)
        for r in rows[1:]:
            print(f"  {r['item_id']}  {r['name']}  ({r['n']} price rows)", file=sys.stderr)
    return rows[0]["item_id"]


def rep_item(ctx, out):
    a = ctx.args
    item_id = resolve_item(ctx, a.item)
    params = [ctx.ah_id, item_id]
    where = "ah_id = ? AND item_id = ?"
    if a.suffix is not None:
        where += " AND suffix = ?"
        params.append(a.suffix)
    if a.source:
        where += " AND source = ?"
        params.append(a.source)
    rows = [dict(r) for r in ctx.con.execute(
        f"SELECT * FROM v_item_history WHERE {where} ORDER BY suffix, day, source", params)]
    for r in rows:
        r["wd"] = WEEKDAYS[r["weekday"]]
        r["flags"] = ("shared" if r["has_shared"] else "") + (" no-own" if not r["has_own"] else "")
        if r["own_low"] is not None and (r["own_low"], r["own_high"]) != (r["low"], r["high"]):
            r["flags"] += f" own {money(r['own_low'])}-{money(r['own_high'])}"
    out.note(f"{ctx.name(item_id)}  (item {item_id})  on {ctx.ah_key}  "
             + ctx.rep.get("item_link_template", "").format(id=item_id))
    suffixes = sorted({r["suffix"] for r in rows})
    if len(suffixes) > 1 and a.suffix is None:
        out.note(f"{len(suffixes)} random suffixes - narrow with --suffix N.")
    out.note("low/high: ff = lowest/highest going rate (avg of cheapest ~15%) of the day's scans; "
             "auctionator = lowest/highest minimum buyout; cj = ladder price.\n")
    out.table([("date", "date", "text"), ("wd", "wd", "text"), ("suffix", "suffix", "int"),
               ("src", "source", "text"), ("low", "low", "money"), ("high", "high", "money"),
               ("avg", "avg", "money"), ("qty", "qty", "int"), ("scans", "n_scans", "int"),
               ("flags", "flags", "text")], rows)
    if out.csv:
        return
    cur = [dict(r) for r in ctx.con.execute(
        "SELECT * FROM v_current_price WHERE ah_id = ? AND item_id = ? ORDER BY suffix, source",
        (ctx.ah_id, item_id))]
    if cur:
        print("\nLatest snapshot per source:", file=out.fh)
        for r in cur:  # auctionator keeps only the (UTC) day of its latest price
            r["at"] = (unix_day_to_date(r["observed_at"] // 86400) + " (day)" if r["source"] == "auctionator"
                       else time.strftime("%Y-%m-%d %H:%M", time.localtime(r["observed_at"])))
        out.table([("suffix", "suffix", "int"), ("src", "source", "text"), ("seen", "at", "text"),
                   ("min_buyout", "min_buyout", "money"), ("going_rate", "going_rate", "money"),
                   ("median", "median", "money"), ("qty", "qty", "int"), ("listings", "listings", "int")], cur)
    for s in suffixes[:3]:
        rate, n = ctx.sell_rate(item_id, s)
        if rate is not None:
            print(f"\nForeverForge sell rate{' (suffix %d)' % s if s else ''}: {rate:.0%} of cheap listings "
                  f"gone per day, from {n} scan-to-scan comparisons.", file=out.fh)
    hp = ctx.con.execute("SELECT hour, avg_low FROM hour_profile WHERE ah_id=? AND item_id=? AND suffix=0 "
                         "ORDER BY hour", (ctx.ah_id, item_id)).fetchall()
    if len(hp) >= 4:
        lo, hi = min(hp, key=lambda r: r[1]), max(hp, key=lambda r: r[1])
        print(f"Cheapest local hour seen: {lo[0]:02d}:00 ({money(lo[1])}); dearest {hi[0]:02d}:00 "
              f"({money(hi[1])}); {len(hp)} hours sampled.", file=out.fh)


def rep_status(ctx, out):
    c = ctx.con
    out.note("Recent ingests:")
    rows = [dict(r) for r in c.execute("SELECT * FROM ingest_log ORDER BY ingest_id DESC LIMIT 8")]
    for r in rows:
        r["started"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["started_at"]))
    out.table([("id", "ingest_id", "int"), ("started", "started", "text"), ("status", "status", "text"),
               ("files", "files_seen", "int"), ("ingested", "files_ingested", "int"),
               ("message", "message", "text")], rows)
    out.note("\nPrice rows per source and auction house:")
    rows = [dict(r) for r in c.execute(
        """SELECT p.source, a.ah_key, COUNT(*) AS n, COUNT(DISTINCT p.item_id || ':' || p.suffix) AS series,
                  MIN(p.date) AS first, MAX(p.date) AS last FROM price_daily p JOIN ah a USING (ah_id)
           GROUP BY p.source, a.ah_key ORDER BY a.ah_key, p.source""")]
    out.table([("source", "source", "text"), ("AH", "ah_key", "text"), ("rows", "n", "int"),
               ("series", "series", "int"), ("first", "first", "text"), ("last", "last", "text")], rows)
    out.note(f"\nItems per day on {ctx.ah_key} (best source), last 21 days:")
    rows = [dict(r) for r in c.execute(
        "SELECT date, COUNT(*) AS n, GROUP_CONCAT(DISTINCT source) AS src FROM daily_best WHERE ah_id = ? "
        "AND day >= ? GROUP BY date ORDER BY date", (ctx.ah_id, today() - 21))]
    out.table([("date", "date", "text"), ("items", "n", "int"), ("sources", "src", "text")], rows)
    n = c.execute("SELECT COUNT(*), COUNT(name), COUNT(vendor_sell) FROM items").fetchone()
    out.note(f"\nItems table: {n[0]:,} items, {n[1]:,} named, {n[2]:,} with vendor price.")


REPORTS = {"buylow": rep_buylow, "volatility": rep_volatility, "margin": rep_margin, "stale": rep_stale,
           "dow": rep_dow, "item": rep_item, "status": rep_status}


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ah", help="auction house key, e.g. PvE-Horde or PvE-Neutral")
    common.add_argument("--csv", action="store_true", help="CSV output (money in copper)")
    common.add_argument("--out", help="write to this file instead of the terminal")
    common.add_argument("--config", help="path to config.json")
    common.add_argument("--top", type=int, help="max rows")
    filt = argparse.ArgumentParser(add_help=False)
    filt.add_argument("--min-days", type=int, help="minimum days of history")
    filt.add_argument("--min-median", help="minimum median price, e.g. 50s or 5000")

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="report", required=True)
    p = sub.add_parser("buylow", parents=[common, filt], help="items priced below their usual level")
    p.add_argument("--max-age", type=int, help="latest day must be within this many days")
    p.add_argument("--min-qty", type=float, help="minimum median quantity listed (liquidity)")
    p.add_argument("--sort", choices=["pct", "profit"], default="pct")
    p = sub.add_parser("volatility", parents=[common, filt], help="spread and coefficient of variation")
    p.add_argument("--sort", choices=["qcd", "spread", "cv"], default="qcd")
    p.add_argument("--min-qty", type=float, help="minimum mean quantity listed")
    p = sub.add_parser("margin", parents=[common, filt], help="profit after AH cut and deposit")
    p.add_argument("--item", help="item ID or name (omit: use the buy-low list)")
    p.add_argument("--suffix", type=int)
    p.add_argument("--buy", help="buy price per unit (default: latest low)")
    p.add_argument("--sell", help="sell price per unit (default: median of earlier days)")
    p.add_argument("--qty", type=int)
    p.add_argument("--duration", type=int, help="auction hours: 12, 24 or 48")
    p.add_argument("--max-age", type=int)
    p.add_argument("--min-qty", type=float)
    p.add_argument("--sort", choices=["pct", "profit"], default="pct")
    p = sub.add_parser("stale", parents=[common, filt], help="last seen / gone from the latest scan")
    p.add_argument("--days", type=int, help="items not seen for at least this many days")
    sub.add_parser("dow", parents=[common], help="day-of-week price index")
    p = sub.add_parser("item", parents=[common], help="full day-by-day history of one item")
    p.add_argument("item", help="item ID or (part of) its name")
    p.add_argument("--suffix", type=int)
    p.add_argument("--source", choices=["ff", "auctionator", "cj"])
    sub.add_parser("status", parents=[common], help="ingest log and data coverage")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    ctx = Ctx(args, cfg)
    out = Out(args)
    try:
        REPORTS[args.report](ctx, out)
    except sqlite3.OperationalError as e:
        raise SystemExit(f"database error: {e} (run ah_ingest.py first?)")
    finally:
        if out.fh is not sys.stdout:
            out.fh.close()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
