"""Shared helpers: config loading, day/date conversion, item keys, money."""
import datetime as _dt
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))

# Auctionator counts days from 2020-01-01 UTC; everything else (ForeverForge,
# CraftersJournal, this database) counts days from 1970-01-01 UTC.
AUCTIONATOR_EPOCH_OFFSET = 18262  # unix day of 2020-01-01
_EPOCH = _dt.date(1970, 1, 1)


def load_config(path=None):
    path = path or os.path.join(HERE, "config.json")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for k in ("database", "snapshot_dir", "log_file"):
        if k in cfg and not os.path.isabs(cfg[k]):
            cfg[k] = os.path.join(HERE, cfg[k])
    return cfg


def unix_day_to_date(day):
    """Days since 1970-01-01 UTC -> 'YYYY-MM-DD'."""
    return (_EPOCH + _dt.timedelta(days=int(day))).isoformat()


def date_to_unix_day(s):
    return (_dt.date.fromisoformat(s) - _EPOCH).days


def auctionator_day_to_unix(day):
    """Auctionator day (days since 2020-01-01 UTC) -> days since 1970-01-01."""
    return int(day) + AUCTIONATOR_EPOCH_OFFSET


def ts_to_unix_day(ts):
    return int(ts) // 86400


def _to_text(k):
    if isinstance(k, bytes):
        return k.decode("utf-8", "replace")
    return str(k)


_PLAIN = re.compile(r"^\d+$")
_GR = re.compile(r"^gr:(\d+):(\d+)$")
_FF = re.compile(r"^(\d+):(\d+)$")


def parse_auctionator_key(k):
    """b'2840' -> (2840, 0); b'gr:9841:11' -> (9841, 11); anything else -> None."""
    s = _to_text(k)
    if _PLAIN.match(s):
        return int(s), 0
    m = _GR.match(s)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def parse_ff_key(k):
    """ForeverForge: b'1445' / 1445 -> (1445, 0); b'4567:14303' -> (4567, 14303)."""
    if isinstance(k, int):
        return k, 0
    s = _to_text(k)
    if _PLAIN.match(s):
        return int(s), 0
    m = _FF.match(s)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def money(copper, signed=False):
    """12345 -> '1g 23s 45c'. None -> '?'."""
    if copper is None:
        return "?"
    copper = int(round(copper))
    sign = "-" if copper < 0 else ("+" if signed and copper > 0 else "")
    c = abs(copper)
    g, s, c = c // 10000, (c // 100) % 100, c % 100
    if g:
        return f"{sign}{g:,}g {s:02d}s {c:02d}c"
    if s:
        return f"{sign}{s}s {c:02d}c"
    return f"{sign}{c}c"


_MONEY = re.compile(r"^\s*(?:(\d+)\s*g)?\s*(?:(\d+)\s*s)?\s*(?:(\d+)\s*c?)?\s*$", re.I)


def parse_money(text):
    """'1g20s5c', '1g', '250s', '12345' (copper) -> copper int."""
    m = _MONEY.match(str(text))
    if not m or not any(m.groups()):
        raise ValueError(f"not a money amount: {text!r} (use e.g. 1g20s5c or copper)")
    g, s, c = (int(x) if x else 0 for x in m.groups())
    return g * 10000 + s * 100 + c
