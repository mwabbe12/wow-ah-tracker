"""Build a self-contained local HTML dashboard from wow_ah.sqlite.

  python ah_dashboard.py [--out dashboard/wow_ah_dashboard.html] [--open]

The page embeds the data (no server, no internet needed) and draws its own
SVG charts: buy-low list with live filters, price history per item, and
scan coverage per day. ah_ingest.py rebuilds it after each ingest that
brings new prices (config "dashboard_after_ingest").

The output holds your own trading data: keep it local (dashboard/ is
git-ignored).
"""
import argparse
import json
import os
import time
import webbrowser

import ah_db
from ah_common import HERE, load_config

TEMPLATE = os.path.join(HERE, "dashboard_template.html")


def build_data(con, cfg):
    rep = cfg.get("reports", {})
    fees = cfg["fees"]
    data = {
        "generated_at": int(time.time()),
        "defaults": {
            "ah": rep.get("default_ah", "PvE-Horde"),
            "min_days": rep.get("min_days", 3),
            "min_median": rep.get("min_median_copper", 500),
            "min_qty": rep.get("min_median_qty", 3),
            "max_age": rep.get("max_age_days", 7),
        },
        "fees": {"duration": fees["default_duration_hours"],
                 "min_deposit": fees.get("min_deposit_copper", 1),
                 "faction": fees["faction"], "neutral": fees["neutral"]},
        "link": rep.get("item_link_template", ""),
        "outlier_cap": cfg.get("outlier_cap_copper"),
        "ahs": [], "names": {}, "vendor": {}, "suffix_names": {},
    }
    cyc = cfg.get("cycles", {})
    cat_list = list(cyc.get("categories", {}).items())  # [(name, [class, subclass])]
    data["cycles"] = {
        "cats": [n for n, _ in cat_list],
        "default_on": cyc.get("default_on", [n for n, _ in cat_list]),
        "reset": cyc.get("raid_reset_weekday"),
        "window": cyc.get("window_days", 56),
        "min_weeks": cyc.get("min_weeks", 2),
        "max_median": cyc.get("max_median_copper", 1000000),
    }
    cat_of_class = {tuple(cs): i for i, (_, cs) in enumerate(cat_list)}
    data["cat"] = {}  # item_id -> index into cycles.cats
    for r in con.execute("SELECT item_id, item_class, item_subclass FROM items WHERE item_subclass IS NOT NULL"):
        i = cat_of_class.get((r["item_class"], r["item_subclass"]))
        if i is not None:
            data["cat"][r["item_id"]] = i
    last = con.execute("SELECT ingest_id, started_at, status FROM ingest_log "
                       "WHERE files_ingested > 0 ORDER BY ingest_id DESC LIMIT 1").fetchone()
    data["last_ingest"] = dict(last) if last else None
    data["suffix_names"] = {r[0]: r[1] for r in con.execute(
        "SELECT suffix, name FROM suffix_names WHERE scheme = 'ff'")}

    used_items = set()
    for ah in con.execute("SELECT ah_id, ah_key, kind FROM ah ORDER BY ah_id").fetchall():
        ah_id = ah["ah_id"]
        # Price series: one entry per item:suffix, days as offsets from day0.
        series = {}
        for r in con.execute("SELECT item_id, suffix, day, low, high, qty, source FROM v_daily_clean "
                             "WHERE ah_id = ? ORDER BY item_id, suffix, day", (ah_id,)):
            key = f"{r['item_id']}:{r['suffix']}"
            s = series.get(key)
            if s is None:
                s = series[key] = {"d0": r["day"], "d": [], "lo": [], "hi": [], "q": [], "src": []}
            s["d"].append(r["day"] - s["d0"])
            s["lo"].append(r["low"])
            s["hi"].append(r["high"])
            s["q"].append(r["qty"])
            s["src"].append({"ff": 0, "auctionator": 1, "cj": 2}.get(r["source"], 3))
            used_items.add(r["item_id"])
        if not series:
            continue
        # Sell-rate estimate per series (ForeverForge).
        rates = {f"{r[0]}:{r[1]}": [round(r[2], 3), r[3]] for r in con.execute(
            "SELECT item_id, suffix, SUM(weighted_share) / NULLIF(SUM(weight), 0), SUM(comparisons) "
            "FROM sell_flow WHERE ah_id = ? GROUP BY item_id, suffix HAVING SUM(weight) > 0", (ah_id,))}
        # Buy-low candidates (filtered further in the page).
        cols = ["item_id", "suffix", "latest_day", "latest_low", "latest_qty", "median_prior",
                "pct_below", "median_qty", "n_days", "source"]
        cand = [[r[c] if c != "median_prior" else round(r[c], 1) for c in cols] for r in con.execute(
            f"SELECT {', '.join(cols)} FROM v_buy_low WHERE ah_id = ? AND pct_below > 0", (ah_id,))]
        coverage = [list(r) for r in con.execute(
            "SELECT day, COUNT(*), SUM(source = 'ff'), SUM(source = 'auctionator'), SUM(source = 'cj') "
            "FROM daily_best WHERE ah_id = ? GROUP BY day ORDER BY day", (ah_id,))]
        # Hour-of-day profile (ForeverForge, your PC's local hour) for category items only.
        hod = {}
        for r in con.execute("SELECT item_id, hour, avg_low, samples FROM hour_profile "
                             "WHERE ah_id = ? AND suffix = 0 ORDER BY item_id, hour", (ah_id,)):
            if r["item_id"] not in data["cat"]:
                continue
            h = hod.setdefault(f"{r['item_id']}:0", [[None] * 24, [0] * 24])
            if 0 <= r["hour"] < 24:
                h[0][r["hour"]] = round(r["avg_low"]) if r["avg_low"] is not None else None
                h[1][r["hour"]] = r["samples"]
        scan = con.execute("SELECT MAX(scan_at) FROM scan WHERE ah_id = ? AND kind = 'full'", (ah_id,)).fetchone()[0]
        data["ahs"].append({"key": ah["ah_key"], "kind": ah["kind"], "series": series, "rates": rates,
                            "cand_cols": cols, "cand": cand, "coverage": coverage, "last_scan": scan,
                            "hod": hod})
    for r in con.execute("SELECT item_id, name, vendor_sell FROM items"):
        if r["item_id"] in used_items:
            if r["name"]:
                data["names"][r["item_id"]] = r["name"]
            if r["vendor_sell"] is not None:
                data["vendor"][r["item_id"]] = r["vendor_sell"]
    return data


def write_dashboard(cfg, out=None):
    out = out or os.path.join(HERE, cfg.get("dashboard_file", "dashboard/wow_ah_dashboard.html"))
    con = ah_db.connect(cfg["database"])
    ah_db.init_db(con)
    ah_db.sync_settings(con, cfg)
    data = build_data(con, cfg)
    con.close()
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read().replace("__DATA__", blob)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    os.replace(tmp, out)  # never leave a half-written page
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--out", help="output HTML file")
    ap.add_argument("--open", action="store_true", help="open it in your default browser")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    t0 = time.time()
    out = write_dashboard(cfg, args.out)
    print(f"wrote {out} ({os.path.getsize(out) / 1e6:.1f} MB) in {time.time() - t0:.1f}s")
    if args.open:
        webbrowser.open("file:///" + os.path.abspath(out).replace("\\", "/"))


if __name__ == "__main__":
    main()
