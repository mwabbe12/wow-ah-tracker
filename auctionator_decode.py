"""Reference decoder for Auctionator's serialized price database (WoW Forever).

Verified against a real Auctionator.lua: five chunks decode to 41,025 map
entries (41,023 items plus the 'suffixes' and 'version' metadata keys), and
every chunk is consumed to the last byte.

Work on BYTES, not text: the chunk strings hold raw binary.
"""
import re
import struct

_LUA_ESC = {ord(c): v for c, v in {
    "n": 10, "r": 13, "t": 9, "a": 7, "b": 8, "f": 12, "v": 11,
    "\\": 92, '"': 34, "'": 39}.items()}
_LUA_ESC[10] = 10  # backslash followed by a real newline
_QUOTE_OR_BACKSLASH = re.compile(rb'["\\]')


def read_lua_string(buf, i):
    """buf[i] must be the opening double quote of a Lua string literal.

    Returns (raw_bytes, index_after_closing_quote). Handles \\n \\r \\t \\\\
    \\" and decimal escapes such as \\000.
    """
    i += 1
    out = bytearray()
    while True:
        m = _QUOTE_OR_BACKSLASH.search(buf, i)
        out += buf[i:m.start()]
        j = m.start()
        if buf[j] == 34:  # closing quote
            return bytes(out), j + 1
        j += 1  # the character after the backslash
        c = buf[j]
        if 48 <= c <= 57:  # \ddd decimal escape, 1 to 3 digits
            k = j
            while k < j + 3 and 48 <= buf[k] <= 57:
                k += 1
            out.append(int(buf[j:k]))
            i = k
        elif c == ord("x"):  # \xhh
            out.append(int(buf[j + 1:j + 3], 16))
            i = j + 3
        else:
            out.append(_LUA_ESC[c])
            i = j + 1


def cbor_decode(b, i=0):
    """Minimal CBOR decoder (no indefinite lengths). Returns (value, next_index).

    Byte strings stay as bytes, so map keys look like b'a', b'2520', b'gr:9841:11'.
    """
    ib = b[i]
    major, info = ib >> 5, ib & 31
    i += 1
    if info < 24:
        val = info
    elif info == 24:
        val = b[i]; i += 1
    elif info == 25:
        val = struct.unpack_from(">H", b, i)[0]; i += 2
    elif info == 26:
        val = struct.unpack_from(">I", b, i)[0]; i += 4
    elif info == 27:
        val = struct.unpack_from(">Q", b, i)[0]; i += 8
    else:
        val = None
        if major != 7:
            raise ValueError("indefinite-length CBOR not supported (byte 0x%02x at %d)" % (ib, i - 1))
    if major == 0:
        return val, i
    if major == 1:
        return -1 - val, i
    if major in (2, 3):
        v = b[i:i + val]
        return (v if major == 2 else v.decode()), i + val
    if major == 4:
        arr = []
        for _ in range(val):
            x, i = cbor_decode(b, i)
            arr.append(x)
        return arr, i
    if major == 5:
        d = {}
        for _ in range(val):
            k, i = cbor_decode(b, i)
            v, i = cbor_decode(b, i)
            d[k] = v
        return d, i
    if major == 7:
        if info == 20: return False, i
        if info == 21: return True, i
        if info == 22: return None, i
        if info == 25: return struct.unpack_from(">e", b, i - 2)[0], i
        if info == 26: return struct.unpack_from(">f", b, i - 4)[0], i
        if info == 27: return struct.unpack_from(">d", b, i - 8)[0], i
    raise ValueError("unsupported CBOR byte 0x%02x at %d" % (ib, i - 1))
