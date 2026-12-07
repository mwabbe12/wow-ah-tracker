"""Unit tests. Run:  python -m unittest discover -s tests -v

The last class runs against the frozen copy of the real Auctionator.lua made
during the first investigation (snapshots/investigate_*), and is skipped
when that copy is not present.
"""
import base64
import glob
import os
import sqlite3
import struct
import sys
import unittest
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import ah_db  # noqa: E402
import ah_sources as S  # noqa: E402
from ah_common import (auctionator_day_to_unix, date_to_unix_day, money,  # noqa: E402
                       parse_auctionator_key, parse_ff_key, parse_money, ts_to_unix_day,
                       unix_day_to_date)
from auctionator_decode import cbor_decode, read_lua_string  # noqa: E402
from lua_sv import as_list, parse_savedvariables  # noqa: E402


# A tiny CBOR encoder, only for building test inputs.
def enc(v):
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, fmt in ((24, ">B"), (25, ">H"), (26, ">I"), (27, ">Q")):
            if n < 1 << (8 * struct.calcsize(fmt)):
                return bytes([major << 5 | info]) + struct.pack(fmt, n)
    if v is None:
        return b"\xf6"
    if v is True:
        return b"\xf5"
    if v is False:
        return b"\xf4"
    if isinstance(v, int):
        return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, float):
        return b"\xfb" + struct.pack(">d", v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return head(3, len(b)) + b
    if isinstance(v, list):
        return head(4, len(v)) + b"".join(enc(x) for x in v)
    if isinstance(v, dict):
        return head(5, len(v)) + b"".join(enc(k) + enc(x) for k, x in v.items())
    raise TypeError(v)


def lua_escape(b):
    """Bytes -> Lua string literal body, escaping the way WoW does (\\ddd for control bytes)."""
    out = bytearray()
    for c in b:
        if c == 34:
            out += b'\\"'
        elif c == 92:
            out += b"\\\\"
        elif c == 10:
            out += b"\\n"
        elif c == 13:
            out += b"\\r"
        elif c < 32 or c == 127:
            out += b"\\%03d" % c
        else:
            out.append(c)
    return bytes(out)


class TestCbor(unittest.TestCase):
    def test_vectors(self):
        cases = {b"\x00": 0, b"\x17": 23, b"\x18\x18": 24, b"\x19\x03\xe8": 1000,
                 b"\x1a\x00\x0f\x42\x40": 1000000, b"\x1b\x00\x00\x00\xe8\xd4\xa5\x10\x00": 1000000000000,
                 b"\x20": -1, b"\x38\x63": -100, b"\xf4": False, b"\xf5": True, b"\xf6": None,
                 b"\x43abc": b"abc", b"\x63abc": "abc", b"\x83\x01\x02\x03": [1, 2, 3],
                 b"\xf9\x3c\x00": 1.0, b"\xfa\x47\xc3\x50\x00": 100000.0,
                 b"\xfb\x3f\xf1\x99\x99\x99\x99\x99\x9a": 1.1}
        for raw, want in cases.items():
            v, end = cbor_decode(raw)
            self.assertEqual(v, want, raw.hex())
            self.assertEqual(end, len(raw))

    def test_nested_map_keys_stay_bytes(self):
        raw = enc({b"2840": {b"m": 140, b"h": {b"2532": 150}, b"l": [], b"a": {b"2532": 7}}})
        v, end = cbor_decode(raw)
        self.assertEqual(end, len(raw))
        self.assertEqual(v[b"2840"][b"h"][b"2532"], 150)
        self.assertEqual(v[b"2840"][b"l"], [])

    def test_auctionator_chunk_header(self):
        # A 10,000-entry map starts b9 27 10, as in the real file.
        self.assertEqual(enc({i: 0 for i in range(10000)})[:3], b"\xb9\x27\x10")

    def test_rejects_indefinite_length(self):
        with self.assertRaises(ValueError):
            cbor_decode(b"\x9f\x01\xff")  # indefinite array


class TestLuaString(unittest.TestCase):
    def test_escapes(self):
        lit = b'"a\\nb\\r\\t\\\\\\"\\000\\0012\\255\\x41"rest'
        s, end = read_lua_string(lit, 0)
        self.assertEqual(s, b'a\nb\r\t\\"\x00\x012\xffA')
        self.assertEqual(lit[end:], b"rest")

    def test_binary_roundtrip(self):
        data = bytes(range(256)) * 3
        lit = b'"' + lua_escape(data) + b'"'
        s, end = read_lua_string(lit, 0)
        self.assertEqual(s, data)
        self.assertEqual(end, len(lit))


class TestSavedVariables(unittest.TestCase):
    def test_parse(self):
        src = (b'\r\nFOO = {\r\n["a"] = 1,\r\n["b"] = -2.5,\r\n[3] = "x",\r\n'
               b'{\r\n"p", -- [1]\r\n"q", -- [2]\r\n},\r\n["n"] = nil,\r\n["t"] = true,\r\n'
               b'["big"] = 1e+20,\r\n}\r\nBAR = "bin\\000ary"\r\n')
        g = parse_savedvariables(src)
        foo = g[b"FOO"]
        self.assertEqual(foo[b"a"], 1)
        self.assertEqual(foo[b"b"], -2.5)
        self.assertEqual(foo[3], b"x")
        self.assertEqual(as_list(foo[1]), [b"p", b"q"])
        self.assertIsNone(foo[b"n"])
        self.assertIs(foo[b"t"], True)
        self.assertEqual(foo[b"big"], 1e20)
        self.assertEqual(g[b"BAR"], b"bin\x00ary")


class TestDays(unittest.TestCase):
    def test_auctionator_day_to_date(self):
        self.assertEqual(unix_day_to_date(auctionator_day_to_unix(2532)), "2026-12-07")
        self.assertEqual(unix_day_to_date(auctionator_day_to_unix(2500)), "2026-11-05")
        self.assertEqual(unix_day_to_date(auctionator_day_to_unix(0)), "2020-01-01")

    def test_unix_day(self):
        self.assertEqual(unix_day_to_date(0), "1970-01-01")
        self.assertEqual(unix_day_to_date(20794), "2026-12-07")  # ForeverForge day
        self.assertEqual(date_to_unix_day("2026-12-07"), 20794)
        self.assertEqual(auctionator_day_to_unix(2532), 20794)

    def test_timestamps_agree(self):
        # 2026-12-07 22:16:25 UTC (a real posting-history time) is unix day 20794
        self.assertEqual(ts_to_unix_day(1796681785), 20794)
        self.assertEqual(ts_to_unix_day(20794 * 86400 - 1), 20793)


class TestKeysAndMoney(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(parse_auctionator_key(b"2840"), (2840, 0))
        self.assertEqual(parse_auctionator_key(b"gr:9841:11"), (9841, 11))
        self.assertIsNone(parse_auctionator_key(b"p:123:4"))
        self.assertEqual(parse_ff_key(b"4567:14303"), (4567, 14303))
        self.assertEqual(parse_ff_key(1445), (1445, 0))

    def test_money(self):
        self.assertEqual(money(12345), "1g 23s 45c")
        self.assertEqual(money(7899), "78s 99c")
        self.assertEqual(money(5), "5c")
        self.assertEqual(money(-250), "-2s 50c")
        self.assertEqual(parse_money("1g20s5c"), 12005)
        self.assertEqual(parse_money("250s"), 25000)
        self.assertEqual(parse_money("1234"), 1234)
        with self.assertRaises(ValueError):
            parse_money("abc")


class TestExtractors(unittest.TestCase):
    def test_auctionator_file(self):
        chunk = enc({b"2840": {b"a": {b"2531": 5, b"2532": 7}, b"h": {b"2531": 160, b"2532": 150},
                               b"l": {b"2532": 140}, b"m": 140},
                     b"gr:9841:11": {b"a": {b"2520": 1}, b"h": {b"2520": 999}, b"l": [], b"m": 999},
                     b"suffixes": True, b"version": 2})
        src = (b'AUCTIONATOR_PRICE_DATABASE = {\r\n["__dbversion"] = 8,\r\n["PvE Horde"] = {\r\n"'
               + lua_escape(chunk) + b'",\r\n["serialized"] = true,\r\n},\r\n}\r\n'
               b'AUCTIONATOR_POSTING_HISTORY = {\r\n["__dbversion"] = 1,\r\n["2840"] = {\r\n{\r\n'
               b'["price"] = 150,\r\n["quantity"] = 20,\r\n["time"] = 1796681785,\r\n},\r\n},\r\n}\r\n')
        b = S.extract_auctionator(src)
        days = {(r["item_id"], r["suffix"], r["day"]): r for r in b.daily}
        self.assertEqual(len(days), 3)
        d = days[(2840, 0, 20794)]
        self.assertEqual((d["low"], d["high"], d["qty"]), (140, 150, 7))
        d = days[(2840, 0, 20793)]
        self.assertEqual((d["low"], d["high"]), (160, 160))  # no 'l' that day: low = high
        self.assertEqual(days[(9841, 11, 20782)]["low"], 999)
        self.assertEqual(len(b.postings), 1)
        self.assertEqual(b.postings[0]["qty"], 20)

    def test_ff_unpack_pieces(self):
        def pack(v):
            co = zlib.compressobj(wbits=-15)
            return base64.b64encode(co.compress(enc(v)) + co.flush())
        day = [100, 120, 220, 2, 10, 2, 1, None, 100, 120]
        db = {b"packed": {b"v": 2, b"pieces": {b"market": {
                1: pack({b"p": [b"PvE-Horde", b"days"], b"d": {b"2840": {20794: day}}}),
                2: pack({b"p": [b"PvE-Horde"], b"d": {b"latestFull": 1796645396}})}}},
              b"market": {b"PvE-Horde": {b"days": {}}}}
        notes = []
        S.ff_unpack_db(db, notes)
        self.assertEqual(notes, [])
        self.assertEqual(db[b"market"][b"PvE-Horde"][b"days"][b"2840"][20794], day)
        b = S.Batch()
        S._ff_book(b, b"PvE-Horde", db[b"market"][b"PvE-Horde"])
        r = b.daily[0]
        self.assertEqual((r["low"], r["high"], r["avg"], r["qty"], r["n_scans"]), (100, 120, 110, 5, 2))
        self.assertEqual((r["has_own"], r["has_shared"], r["own_low"]), (1, 0, 100))


class TestUpsert(unittest.TestCase):
    def test_merge_never_loses_history(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        ah_db.init_db(con)
        cfg = {"realm_group": "PvE", "ah_aliases": {}}
        cache = {}

        def batch(low, high, qty, n):
            b = S.Batch()
            b.daily.append(dict(source="ff", ah=b"PvE-Horde", item_id=2840, suffix=0, day=20794,
                                low=low, high=high, avg=None, qty=qty, n_scans=n, own_low=low,
                                own_high=high, has_own=1, has_shared=0))
            return b
        ah_db.write_batch(con, batch(140, 150, 7, 3), cfg, 1, cache)
        ah_db.write_batch(con, batch(145, 170, 9, 2), cfg, 2, cache)  # e.g. after an addon reset
        r = con.execute("SELECT low, high, qty, n_scans, first_ingest, last_ingest FROM price_daily").fetchone()
        self.assertEqual(tuple(r), (140, 170, 7, 3, 1, 2))
        self.assertEqual(con.execute("SELECT ah_key, kind FROM ah").fetchone()[:], ("PvE-Horde", "faction"))

    def test_canonical_ah(self):
        cfg = {"realm_group": "PvE", "ah_aliases": {"cj": {"gm15-Horde": "PvE-Horde"}}}
        self.assertEqual(ah_db.canonical_ah("auctionator", "PvE Horde", cfg), "PvE-Horde")
        self.assertEqual(ah_db.canonical_ah("cj", "gm15-Horde", cfg), "PvE-Horde")
        self.assertEqual(ah_db.canonical_ah("cj", "gm9-Alliance", cfg), "PvE-Alliance")
        self.assertEqual(ah_db.canonical_ah("ff", "PvE-Neutral", cfg), "PvE-Neutral")


FROZEN = sorted(glob.glob(os.path.join(ROOT, "snapshots", "investigate_*", "account", "Auctionator.lua")))


@unittest.skipUnless(FROZEN, "no frozen copy of the real Auctionator.lua")
class TestRealAuctionatorFile(unittest.TestCase):
    """The figures verified in the first investigation (file written 2026-12-07 17:43)."""

    def test_chunks_items_days(self):
        with open(FROZEN[0], "rb") as f:
            buf = f.read()
        g = parse_savedvariables(buf, only={b"AUCTIONATOR_PRICE_DATABASE"})
        chunks = as_list(g[b"AUCTIONATOR_PRICE_DATABASE"][b"PvE Horde"])
        self.assertEqual(len(chunks), 5)
        items = {}
        for c in chunks:
            v, end = cbor_decode(c)
            self.assertEqual(end, len(c))
            items.update(v)
        self.assertEqual(len(items), 41025)  # 41,023 items + 'suffixes' + 'version'
        b = S.extract_auctionator(buf)
        keys = {(r["item_id"], r["suffix"]) for r in b.daily}
        self.assertEqual(len(keys), 41023)
        days = [r["day"] for r in b.daily]
        self.assertEqual(unix_day_to_date(min(days)), "2026-11-05")
        self.assertEqual(unix_day_to_date(max(days)), "2026-12-07")
        self.assertEqual(sum(1 for k in keys if k[1]), 33554)


if __name__ == "__main__":
    unittest.main()
