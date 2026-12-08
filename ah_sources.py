"""Extractors: turn one addon file (bytes) into plain rows for the database.

Each extractor returns a Batch. Nothing here touches the database or the
game folder; ah_ingest.py feeds these the bytes of a copied file.

Formats were worked out from the real files and each addon's own Lua source
(see README "Data sources").
"""
import base64
import re
import zlib
from dataclasses import dataclass, field

from ah_common import (auctionator_day_to_unix, parse_auctionator_key,
                       parse_ff_key, ts_to_unix_day)
from auctionator_decode import cbor_decode
from lua_sv import as_list, parse_savedvariables


@dataclass
class Batch:
    """Rows extracted from one file. AH keys are the addon's own (source_key)."""
    daily: list = field(default_factory=list)      # dicts, see db.upsert_daily
    snapshots: list = field(default_factory=list)
    scans: list = field(default_factory=list)
    flows: list = field(default_factory=list)
    hours: list = field(default_factory=list)
    postings: list = field(default_factory=list)
    sales: list = field(default_factory=list)
    deposits: list = field(default_factory=list)
    purchases: list = field(default_factory=list)
    items: list = field(default_factory=list)      # name / vendor info
    suffix_names: list = field(default_factory=list)
    notes: list = field(default_factory=list)      # human-readable warnings

    def counts(self):
        return {k: len(v) for k, v in self.__dict__.items() if k != "notes" and v}


def _txt(b):
    if b is None:
        return None
    if isinstance(b, bytes):
        return b.decode("utf-8", "replace")
    return str(b)


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _int(v):
    v = _num(v)
    return int(round(v)) if v is not None else None


def _arr(v, i):
    """1-based element i of a Lua array that may be a list (CBOR) or a dict (Lua)."""
    if isinstance(v, list):
        return v[i - 1] if len(v) >= i else None
    if isinstance(v, dict):
        return v.get(i)
    return None


def _items_of(t):
    """Iterate a Lua/CBOR table's (key, value) pairs; lists count from 1."""
    if isinstance(t, dict):
        return t.items()
    if isinstance(t, list):
        return enumerate(t, 1)
    return ()


# --------------------------------------------------------------------------
# Auctionator
# --------------------------------------------------------------------------

def extract_auctionator(buf):
    b = Batch()
    g = parse_savedvariables(buf, only={b"AUCTIONATOR_PRICE_DATABASE",
                                        b"AUCTIONATOR_POSTING_HISTORY"})
    db = g.get(b"AUCTIONATOR_PRICE_DATABASE") or {}
    for ah_key, tbl in db.items():
        if not isinstance(tbl, dict):
            continue  # __dbversion
        entries = {}
        if tbl.get(b"serialized"):
            for chunk in as_list(tbl):
                if isinstance(chunk, bytes):
                    v, end = cbor_decode(chunk)
                    if end != len(chunk):
                        b.notes.append(f"auctionator {_txt(ah_key)}: chunk not fully consumed")
                    entries.update(v)
                # dict chunks are metadata ({suffixes, version})
        else:
            entries = {k: v for k, v in tbl.items() if isinstance(v, dict)}
        skipped = 0
        for key, val in entries.items():
            parsed = parse_auctionator_key(key)
            if parsed is None or not isinstance(val, dict):
                if parsed is None and key not in (b"suffixes", b"version", b"serialized"):
                    skipped += 1
                continue
            item_id, suffix = parsed
            h = val.get(b"h") or {}
            l = val.get(b"l") or {}
            a = val.get(b"a") or {}
            if not isinstance(l, dict):
                l = {}  # empty list when no day has a distinct low
            if not isinstance(a, dict):
                a = {}
            if not isinstance(h, dict):
                h = {}
            days = set(h) | set(a)
            last_day = None
            for d in days:
                try:
                    aday = int(d)
                except (TypeError, ValueError):
                    continue
                hi = _int(h.get(d))
                lo = _int(l.get(d, h.get(d)))
                day = auctionator_day_to_unix(aday)
                b.daily.append(dict(source="auctionator", ah=ah_key, item_id=item_id, suffix=suffix,
                                    day=day, low=lo, high=hi, avg=None, qty=_int(a.get(d)),
                                    n_scans=None, own_low=None, own_high=None,
                                    has_own=1, has_shared=0))
                if hi is not None and (last_day is None or day > last_day):
                    last_day = day
            m = _int(val.get(b"m"))
            if m is not None and last_day is not None:
                # Auctionator keeps no time for 'm': it belongs to the latest day.
                b.snapshots.append(dict(source="auctionator", ah=ah_key, item_id=item_id, suffix=suffix,
                                        observed_at=last_day * 86400, min_buyout=m, going_rate=None,
                                        median=None, avg_price=None, qty=None, listings=None))
        if skipped:
            b.notes.append(f"auctionator {_txt(ah_key)}: {skipped} keys of an unknown form skipped")

    ph = g.get(b"AUCTIONATOR_POSTING_HISTORY") or {}
    for key, rows in ph.items():
        if not isinstance(rows, dict):
            continue  # __dbversion
        parsed = parse_auctionator_key(key)
        for r in as_list(rows):
            if not isinstance(r, dict):
                continue
            b.postings.append(dict(item_key=_txt(key),
                                   item_id=parsed[0] if parsed else None,
                                   suffix=parsed[1] if parsed else None,
                                   posted_at=_int(r.get(b"time")), price=_int(r.get(b"price")),
                                   qty=_int(r.get(b"quantity"))))
    return b


# --------------------------------------------------------------------------
# ForeverForge Auction
# --------------------------------------------------------------------------

def _ff_unpack_string(s):
    """C_EncodingUtil: base64 -> raw deflate -> CBOR."""
    raw = base64.b64decode(s + b"=" * (-len(s) % 4))
    data = zlib.decompress(raw, -15)
    v, end = cbor_decode(data)
    if end != len(data):
        raise ValueError("packed value not fully consumed")
    return v


def _deep_merge(dst, src):
    for k, v in _items_of(src):
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def ff_unpack_db(db, notes):
    """Rebuild the plain tables from db['packed'] (FF's Core.lua A.Unpack)."""
    p = db.get(b"packed")
    if not isinstance(p, dict):
        return db
    pieces = p.get(b"pieces") if isinstance(p.get(b"pieces"), dict) else {}
    for field_name, lst in pieces.items():
        root = db.get(field_name)
        if not isinstance(root, dict):
            root = {}
            db[field_name] = root
        for blob in as_list(lst) if isinstance(lst, dict) else (lst or []):
            try:
                piece = _ff_unpack_string(blob)
            except Exception as e:  # keep going; report it
                notes.append(f"ff: a packed piece of {_txt(field_name)} did not read: {e}")
                continue
            t = root
            for k in piece.get(b"p", []):
                if not isinstance(t.get(k), dict):
                    t[k] = {}
                t = t[k]
            for k, v in _items_of(piece.get(b"d")):
                t[k] = v
    for field_name, blob in p.items():
        if field_name in (b"v", b"pieces") or not isinstance(blob, bytes):
            continue
        try:
            db[field_name] = _ff_unpack_string(blob)
        except Exception as e:
            notes.append(f"ff: packed {_txt(field_name)} did not read: {e}")
    return db


def extract_ff_account(buf):
    b = Batch()
    g = parse_savedvariables(buf, only={b"ForeverForgeAuctionDB"})
    db = g.get(b"ForeverForgeAuctionDB")
    if not isinstance(db, dict):
        b.notes.append("ff: no ForeverForgeAuctionDB")
        return b
    db = ff_unpack_db(db, b.notes)
    market = db.get(b"market") or {}
    for ah_key, book in market.items():
        if not isinstance(book, dict):
            continue
        _ff_book(b, ah_key, book)
    # 'prices' (daily lowest per realm group, no faction) is skipped on purpose:
    # it cannot be tied to one auction house.

    for item_id, by_name in _items_of(db.get(b"suffixSeen")):
        for name, suffix in _items_of(by_name):
            if isinstance(suffix, int):
                b.suffix_names.append(dict(scheme="ff", suffix=suffix, name=_txt(name)))

    paid = db.get(b"paid") or {}
    for key, e in _items_of(paid.get(b"items")):
        if isinstance(e, dict):
            b.purchases.append(dict(kind="item", purchase_key=_txt(key), item_id=_int(e.get(b"id")),
                                    bought_at=_int(e.get(b"t")), source=_txt(e.get(b"s")),
                                    each_price=_int(e.get(b"e")), qty=1, character=_txt(e.get(b"c"))))
    for key, e in _items_of(paid.get(b"stacks")):
        if isinstance(e, dict):
            b.purchases.append(dict(kind="stack", purchase_key=_txt(key), item_id=_int(key),
                                    bought_at=_int(e.get(b"t")), source=_txt(e.get(b"s")),
                                    each_price=_int(e.get(b"e")), qty=_int(e.get(b"n")),
                                    character=_txt(e.get(b"c"))))
    return b


def _ff_book(b, ah_key, book):
    latest_full = _int(book.get(b"latestFull"))
    if latest_full:
        b.scans.append(dict(source="ff", ah=ah_key, scan_at=latest_full, kind="full",
                            items=_int(book.get(b"lastScanItems")), auctions=None))
    for key, days in _items_of(book.get(b"days")):
        parsed = parse_ff_key(key)
        if parsed is None:
            continue
        item_id, suffix = parsed
        for d, v in _items_of(days):
            if not isinstance(d, int):
                continue
            lo, hi = _int(_arr(v, 1)), _int(_arr(v, 2))
            if lo is None:
                continue
            s, n = _num(_arr(v, 3)), _int(_arr(v, 4))
            qs, qn = _num(_arr(v, 5)), _int(_arr(v, 6))
            own, shared = _arr(v, 7), _arr(v, 8)
            own_lo, own_hi = _int(_arr(v, 9)), _int(_arr(v, 10))
            if own_lo is None and own and not shared:
                own_lo, own_hi = lo, hi  # day noted before FF 2.8.8, own scans only
            b.daily.append(dict(source="ff", ah=ah_key, item_id=item_id, suffix=suffix, day=d,
                                low=lo, high=hi if hi is not None else lo,
                                avg=int(round(s / n)) if s is not None and n else None,
                                qty=int(round(qs / qn)) if qs is not None and qn else None,
                                n_scans=n, own_low=own_lo, own_high=own_hi,
                                has_own=1 if own else 0, has_shared=1 if shared else 0))
    for key, e in _items_of(book.get(b"items")):
        parsed = parse_ff_key(key)
        if parsed is None or not isinstance(e, dict):
            continue
        t = _int(e.get(b"t"))
        if not t:
            continue
        b.snapshots.append(dict(source="ff", ah=ah_key, item_id=parsed[0], suffix=parsed[1],
                                observed_at=t, min_buyout=_int(e.get(b"low")),
                                going_rate=_int(e.get(b"rate")), median=None, avg_price=None,
                                qty=_int(e.get(b"qty")), listings=None))
    for key, f in _items_of(book.get(b"flow")):
        parsed = parse_ff_key(key)
        if parsed is None:
            continue
        for d, v in _items_of(f):
            if isinstance(d, int):
                b.flows.append(dict(ah=ah_key, item_id=parsed[0], suffix=parsed[1], day=d,
                                    weight=_num(_arr(v, 1)), weighted_share=_num(_arr(v, 2)),
                                    comparisons=_int(_arr(v, 3))))
    for key, h in _items_of(book.get(b"hod")):
        parsed = parse_ff_key(key)
        if parsed is None or not isinstance(h, dict):
            continue
        at = _int(h.get(b"at"))
        for hr, v in h.items():
            if isinstance(hr, int) and 0 <= hr <= 23:
                total, cnt = _num(_arr(v, 1)), _num(_arr(v, 2))
                if total is not None and cnt:
                    b.hours.append(dict(ah=ah_key, item_id=parsed[0], suffix=parsed[1], hour=hr,
                                        avg_low=int(round(total / cnt)), samples=cnt,
                                        as_of=at * 3600 if at else None))


def extract_ff_char(buf, character):
    b = Batch()
    g = parse_savedvariables(buf, only={b"ForeverForgeAuctionCharDB"})
    db = g.get(b"ForeverForgeAuctionCharDB")
    if not isinstance(db, dict):
        return b
    for _, s in _items_of(db.get(b"sold")):
        if not isinstance(s, dict) or not s.get(b"at"):
            continue
        b.sales.append(dict(character=character, auction_id=_int(s.get(b"auctionID")) or 0,
                            sold_at=_int(s.get(b"at")), item_id=_int(s.get(b"itemID")),
                            name=_txt(s.get(b"name")), qty=_int(s.get(b"qty")),
                            unit_price=_int(s.get(b"unit")),
                            qty_guess=1 if s.get(b"qtyGuess") else 0,
                            commodity=1 if s.get(b"commodity") else 0))
        if s.get(b"itemID") and s.get(b"name"):
            b.items.append(dict(item_id=_int(s[b"itemID"]), name=_txt(s[b"name"]), name_source="ff_sold"))
    for aid, e in _items_of(db.get(b"ownedPrices")):
        if not isinstance(e, dict):
            continue
        b.deposits.append(dict(character=character, auction_id=_int(aid), posted_at=_int(e.get(b"at")),
                               item_id=_int(e.get(b"itemID")), name=_txt(e.get(b"item")),
                               qty=_int(e.get(b"qty")), unit_price=_int(e.get(b"unit")),
                               deposit=_int(e.get(b"deposit")), deposit_qty=_int(e.get(b"depQty")),
                               commodity=1 if e.get(b"commodity") else 0))
    return b


# --------------------------------------------------------------------------
# Crafter's Journal
# --------------------------------------------------------------------------

_SNAP = re.compile(rb";(\d+):(\d+):(\d+):?(\d*):?(\d*)")


def extract_cj(buf):
    b = Batch()
    g = parse_savedvariables(buf, only={b"CraftersJournalDB"})
    db = g.get(b"CraftersJournalDB")
    if not isinstance(db, dict):
        b.notes.append("cj: no CraftersJournalDB")
        return b
    for ah_key, s in _items_of(db.get(b"scans")):
        if not isinstance(s, dict) or not s.get(b"time"):
            continue
        t = _int(s[b"time"])
        b.scans.append(dict(source="cj", ah=ah_key, scan_at=t, kind="full",
                            items=len(s.get(b"items") or {}), auctions=_int(s.get(b"total"))))
        for item_id, e in _items_of(s.get(b"items")):
            if isinstance(item_id, int) and isinstance(e, dict):
                b.snapshots.append(dict(source="cj", ah=ah_key, item_id=item_id, suffix=0, observed_at=t,
                                        min_buyout=_int(e.get(b"minUnit")), going_rate=None,
                                        median=_int(e.get(b"median")), avg_price=_int(e.get(b"avgUnit")),
                                        qty=_int(e.get(b"quantity")), listings=_int(e.get(b"listings"))))
    # history: ";itemID:min:auctions:median:units" snapshots of tracked items
    for ah_key, hist in _items_of(db.get(b"history")):
        for _, h in _items_of(hist):
            if not isinstance(h, dict) or not h.get(b"time") or not isinstance(h.get(b"snap"), bytes):
                continue
            t = _int(h[b"time"])
            b.scans.append(dict(source="cj", ah=ah_key, scan_at=t, kind="tracked", items=None, auctions=None))
            for m in _SNAP.finditer(h[b"snap"]):
                iid, mn, auctions, med, units = m.groups()
                b.snapshots.append(dict(source="cj", ah=ah_key, item_id=int(iid), suffix=0, observed_at=t,
                                        min_buyout=int(mn), going_rate=None,
                                        median=int(med) if med else None, avg_price=None,
                                        qty=int(units) if units else None, listings=int(auctions)))
    # investPrices: itemID -> "day:price;..." (ladder price with enough units, last scan of the day)
    for ah_key, per_item in _items_of(db.get(b"investPrices")):
        for item_id, s in _items_of(per_item):
            if not isinstance(item_id, int) or not isinstance(s, bytes):
                continue
            for part in s.split(b";"):
                if b":" not in part:
                    continue
                d, p = part.split(b":", 1)
                try:
                    d, p = int(d), int(p)
                except ValueError:
                    continue
                b.daily.append(dict(source="cj", ah=ah_key, item_id=item_id, suffix=0, day=d,
                                    low=p, high=p, avg=None, qty=None, n_scans=None,
                                    own_low=None, own_high=None, has_own=1, has_shared=0))
    return b


# --------------------------------------------------------------------------
# Item names and vendor prices
# --------------------------------------------------------------------------

_QUESTIE_ITEM = re.compile(rb"^## X-Item-(\d+)-S: (\S+)", re.M)


def extract_questiedb(buf):
    """QuestieDB_Forever.toc: '## X-Item-<id>-S: <base64 CBOR>', field 1 = name."""
    b = Batch()
    for m in _QUESTIE_ITEM.finditer(buf):
        try:
            v, _ = cbor_decode(base64.b64decode(m.group(2)))
        except Exception:
            continue
        name = v.get(1) if isinstance(v, dict) else (v[0] if isinstance(v, list) and v else None)
        if isinstance(name, bytes):
            b.items.append(dict(item_id=int(m.group(1)), name=_txt(name), name_source="questiedb"))
    return b


TSM_FIELDS = ("item_string", "name", "item_level", "min_level", "max_stack", "vendor_sell",
              "inv_slot", "texture", "class_id", "subclass_id", "quality", "is_bop",
              "is_reagent", "expansion", "crafted_quality")


def extract_tsm_items(buf):
    """TSMItemInfoDB.data: base64 -> deflate -> CBOR array of 15-field records."""
    b = Batch()
    g = parse_savedvariables(buf, only={b"TSMItemInfoDB"})
    t = g.get(b"TSMItemInfoDB")
    if not isinstance(t, dict) or not isinstance(t.get(b"data"), bytes):
        return b
    data = zlib.decompress(base64.b64decode(t[b"data"]), -15)
    flat, i = [], 0
    while i < len(data):
        v, i = cbor_decode(data, i)
        flat.extend(v if isinstance(v, list) else [v])
    n = len(TSM_FIELDS)
    if len(flat) % n or not all(isinstance(flat[j], bytes) and flat[j].startswith(b"i:")
                                for j in range(0, min(len(flat), 50 * n), n)):
        b.notes.append("tsm: item cache layout not recognised; skipped")
        return b
    for j in range(0, len(flat), n):
        r = dict(zip(TSM_FIELDS, flat[j:j + n]))
        m = re.match(rb"^i:(\d+)$", r["item_string"])
        if not m:
            continue  # variants with bonus IDs etc.
        vs = r["vendor_sell"]
        b.items.append(dict(item_id=int(m.group(1)), name=_txt(r["name"]), name_source="tsm",
                            vendor_sell=vs if isinstance(vs, int) and vs >= 0 else None,
                            max_stack=_int(r["max_stack"]), quality=_int(r["quality"]),
                            item_class=_int(r["class_id"]), item_subclass=_int(r["subclass_id"]),
                            item_level=_int(r["item_level"])))
    return b


_LINK = re.compile(rb"\|Hitem:(\d+)[^|]*\|h\[([^\]]+)\]")


def extract_link_names(buf, source="aucscan"):
    """Item names from chat-style item links anywhere in a file."""
    b = Batch()
    seen = {}
    for m in _LINK.finditer(buf):
        seen[int(m.group(1))] = m.group(2)
    for iid, name in seen.items():
        b.items.append(dict(item_id=iid, name=_txt(name), name_source=source))
    return b


NAME_PRIORITY = {"questiedb": 1, "tsm": 2, "aucscan": 3, "ff_sold": 4}
