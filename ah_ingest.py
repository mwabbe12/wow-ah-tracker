"""Ingest auction data from WoW Forever SavedVariables into wow_ah.sqlite.

Safe to re-run. For every source file it:
  1. skips it if mtime and size match the last ingest,
  2. waits until the file has not changed for `file_stable_seconds`
     (the game may be mid-write) - otherwise defers it to the next run,
  3. copies it (read, re-check size/mtime, retry), and if the content hash
     changed, saves the copy under snapshots/<run time>/ and ingests it.

Only ever reads the game folder.

Usage:  python ah_ingest.py [--force] [--quiet] [--config config.json]
"""
import argparse
import glob
import gzip
import hashlib
import logging
import os
import sys
import time

import ah_db
import ah_sources as S
from ah_common import load_config

# (kind, glob relative to the _forever_ folder)
SOURCES = [
    ("questiedb", "Interface/AddOns/QuestieDB/QuestieDB_Forever.toc"),
    ("tsm_items", "WTF/Account/*/SavedVariables/TradeSkillMaster.lua"),
    ("aucscan", "WTF/Account/*/SavedVariables/Auc-ScanData.lua"),
    ("auctionator", "WTF/Account/*/SavedVariables/Auctionator.lua"),
    ("ff_account", "WTF/Account/*/SavedVariables/ForeverForge_Auction.lua"),
    ("ff_char", "WTF/Account/*/*/*/SavedVariables/ForeverForge_Auction.lua"),
    ("cj", "WTF/Account/*/SavedVariables/CraftersJournal.lua"),
]

COPY_RETRIES = 5
log = logging.getLogger("ah_ingest")


def discover(forever_dir):
    out = []
    for kind, pattern in SOURCES:
        for p in sorted(glob.glob(os.path.join(forever_dir, pattern))):
            out.append((kind, os.path.normpath(p)))
    return out


def character_of(path):
    # ...\WTF\Account\<acct>\<realm>\<Char>\SavedVariables\file.lua
    parts = os.path.normpath(path).split(os.sep)
    return parts[-3]


def extract(kind, data, path):
    if kind == "auctionator":
        return S.extract_auctionator(data)
    if kind == "ff_account":
        return S.extract_ff_account(data)
    if kind == "ff_char":
        return S.extract_ff_char(data, character_of(path))
    if kind == "cj":
        return S.extract_cj(data)
    if kind == "questiedb":
        return S.extract_questiedb(data)
    if kind == "tsm_items":
        return S.extract_tsm_items(data)
    if kind == "aucscan":
        return S.extract_link_names(data, "aucscan")
    raise ValueError(kind)


def read_stable(path, stable_seconds):
    """Return (bytes, stat) of a file that is not being written, or (None, reason)."""
    for attempt in range(COPY_RETRIES):
        try:
            st = os.stat(path)
            age = time.time() - st.st_mtime
            if age < stable_seconds:
                return None, f"changed {age:.0f}s ago; deferred"
            with open(path, "rb") as f:
                data = f.read()
            st2 = os.stat(path)
            if (st2.st_mtime_ns, st2.st_size) == (st.st_mtime_ns, st.st_size) == (st.st_mtime_ns, len(data)):
                return data, st
            reason = "changed while copying"
        except OSError as e:
            reason = f"read failed: {e}"
        time.sleep(1 + attempt * 2)
    return None, reason + f" (after {COPY_RETRIES} tries)"


def save_snapshot(cfg, run_dir, path, data):
    rel = os.path.relpath(path, cfg["wow_forever_dir"])
    dest = os.path.join(cfg["snapshot_dir"], run_dir, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if cfg.get("snapshot_compress", True):
        dest += ".gz"
        with gzip.open(dest, "wb", compresslevel=6) as f:
            f.write(data)
    else:
        with open(dest, "wb") as f:
            f.write(data)
    return dest


class Lock:
    """Stops a scheduled run and a manual run from overlapping."""
    def __init__(self, path, stale_seconds=3600):
        self.path, self.stale = path, stale_seconds

    def __enter__(self):
        try:
            if time.time() - os.path.getmtime(self.path) > self.stale:
                os.remove(self.path)
        except OSError:
            pass
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise SystemExit("another ingest is running (remove %s if not)" % self.path)
        os.write(self.fd, str(os.getpid()).encode())
        return self

    def __exit__(self, *exc):
        os.close(self.fd)
        os.remove(self.path)


def run(cfg, force=False):
    con = ah_db.connect(cfg["database"])
    ah_db.init_db(con)
    ah_db.sync_settings(con, cfg)
    started = int(time.time())
    run_dir = time.strftime("%Y%m%d_%H%M%S")
    ingest_id = con.execute("INSERT INTO ingest_log (started_at, status) VALUES (?, 'running')",
                            (started,)).lastrowid
    con.commit()
    files = discover(cfg["wow_forever_dir"])
    if not files:
        raise SystemExit("no source files under %s - check wow_forever_dir in config.json"
                         % cfg["wow_forever_dir"])
    ah_cache, n_ingested, problems, changed_prices = {}, 0, [], False
    for kind, path in files:
        t0 = time.time()
        st = os.stat(path)
        prev = con.execute("SELECT mtime_ns, size, sha256 FROM source_file WHERE path=?", (path,)).fetchone()
        if not force and prev and (prev["mtime_ns"], prev["size"]) == (st.st_mtime_ns, st.st_size):
            continue  # unchanged: not logged per file to keep the log short
        data, info = read_stable(path, cfg.get("file_stable_seconds", 20))
        if data is None:
            log.info("%s: %s", path, info)
            _file_log(con, ingest_id, path, kind, "deferred", None, time.time() - t0, info)
            problems.append(f"{os.path.basename(path)}: {info}")
            con.commit()
            continue
        st = info
        sha = hashlib.sha256(data).hexdigest()
        if not force and prev and prev["sha256"] == sha:
            con.execute("UPDATE source_file SET mtime_ns=?, size=?, last_status='same-hash' WHERE path=?",
                        (st.st_mtime_ns, st.st_size, path))
            _file_log(con, ingest_id, path, kind, "same-hash", None, time.time() - t0, None)
            con.commit()
            continue
        snap = save_snapshot(cfg, run_dir, path, data) if not (prev and prev["sha256"] == sha) else None
        try:
            batch = extract(kind, data, path)
            con.execute("SAVEPOINT f")
            ah_db.write_batch(con, batch, cfg, ingest_id, ah_cache)
            con.execute("RELEASE f")
        except Exception as e:  # one bad file must not stop the rest
            con.execute("ROLLBACK TO f") if con.in_transaction else None
            log.exception("%s failed", path)
            _file_log(con, ingest_id, path, kind, "error", None, time.time() - t0, repr(e))
            con.execute("""INSERT INTO source_file (path, kind, last_ingest, last_snapshot, last_status)
                           VALUES (?,?,?,?, 'error') ON CONFLICT(path) DO UPDATE SET last_status='error',
                           last_snapshot=excluded.last_snapshot""", (path, kind, ingest_id, snap))
            problems.append(f"{os.path.basename(path)}: {e!r}")
            con.commit()
            continue
        con.execute("""INSERT INTO source_file VALUES (?,?,?,?,?,?,?, 'ingested')
                       ON CONFLICT(path) DO UPDATE SET kind=excluded.kind, mtime_ns=excluded.mtime_ns,
                       size=excluded.size, sha256=excluded.sha256, last_ingest=excluded.last_ingest,
                       last_snapshot=excluded.last_snapshot, last_status='ingested'""",
                    (path, kind, st.st_mtime_ns, st.st_size, sha, ingest_id, snap))
        counts = batch.counts()
        _file_log(con, ingest_id, path, kind, "ingested", ah_db.json.dumps(counts),
                  time.time() - t0, "; ".join(batch.notes) or None)
        con.commit()
        n_ingested += 1
        changed_prices |= bool(batch.daily)
        log.info("%s [%s] %s %.1fs%s", path, kind, counts, time.time() - t0,
                 (" NOTE " + "; ".join(batch.notes)) if batch.notes else "")
    if changed_prices or force:
        t0 = time.time()
        ah_db.rebuild_daily_best(con)
        log.info("rebuilt daily_best in %.1fs", time.time() - t0)
    status = "ok" if not problems else "partial"
    con.execute("UPDATE ingest_log SET finished_at=?, status=?, files_seen=?, files_ingested=?, message=? "
                "WHERE ingest_id=?", (int(time.time()), status, len(files), n_ingested,
                                      "; ".join(problems) or None, ingest_id))
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    if (changed_prices or force) and cfg.get("dashboard_after_ingest", True):
        try:
            import ah_dashboard
            t0 = time.time()
            out = ah_dashboard.write_dashboard(cfg)
            log.info("rebuilt dashboard %s in %.1fs", out, time.time() - t0)
        except Exception as e:  # the dashboard must never break an ingest
            log.warning("dashboard rebuild failed: %s", e)
    return ingest_id, n_ingested, problems


def _file_log(con, ingest_id, path, kind, status, rows, seconds, error):
    con.execute("INSERT OR REPLACE INTO ingest_file VALUES (?,?,?,?,?,?,?)",
                (ingest_id, path, kind, status, rows, round(seconds, 2), error))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="path to config.json")
    ap.add_argument("--force", action="store_true", help="re-read every file even if unchanged")
    ap.add_argument("--quiet", action="store_true", help="log to the log file only")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    os.makedirs(os.path.dirname(cfg["log_file"]), exist_ok=True)
    handlers = [logging.FileHandler(cfg["log_file"], encoding="utf-8")]
    if not args.quiet and sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")
    with Lock(cfg["database"] + ".lock"):
        ingest_id, n, problems = run(cfg, force=args.force)
    log.info("ingest %d done: %d file(s) ingested%s", ingest_id, n,
             ("; problems: " + "; ".join(problems)) if problems else "")
    return 1 if problems and n == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
