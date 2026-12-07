"""Minimal parser for WoW SavedVariables files (standard library only).

SavedVariables are a restricted Lua subset written by the game client:

    NAME = <value>
    <value> := { [key] = value, value, ... } | "string" | number | true | false | nil

Strings are returned as raw ``bytes`` (never decoded), because some addons
store binary data in them. Tables come back as ``LuaTable``: a dict whose
array part (bare values) is keyed 1, 2, 3 ... exactly as Lua would.
Use ``as_list(t)`` to turn a pure array table into a Python list.
"""
import re

from auctionator_decode import read_lua_string

_WS = re.compile(rb"(?:\s+|--[^\n]*)*")
_NUM = re.compile(rb"-?(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|inf|nan)")
_NAME = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*")


class LuaTable(dict):
    """A Lua table: a dict with an implicit 1-based array part."""


def as_list(t):
    """Return the array part of a LuaTable (or [] for an empty table)."""
    if not isinstance(t, dict):
        return t
    out = []
    i = 1
    while i in t:
        out.append(t[i])
        i += 1
    return out


class _Parser:
    def __init__(self, buf):
        self.b = buf
        self.i = 0

    def ws(self):
        self.i = _WS.match(self.b, self.i).end()

    def expect(self, ch):
        self.ws()
        if self.b[self.i:self.i + 1] != ch:
            raise ValueError("expected %r at byte %d, got %r"
                             % (ch, self.i, self.b[self.i:self.i + 20]))
        self.i += 1

    def value(self):
        self.ws()
        c = self.b[self.i:self.i + 1]
        if c == b"{":
            return self.table()
        if c == b'"':
            s, self.i = read_lua_string(self.b, self.i)
            return s
        if self.b.startswith(b"true", self.i):
            self.i += 4
            return True
        if self.b.startswith(b"false", self.i):
            self.i += 5
            return False
        if self.b.startswith(b"nil", self.i):
            self.i += 3
            return None
        m = _NUM.match(self.b, self.i)
        if not m:
            raise ValueError("unexpected %r at byte %d" % (self.b[self.i:self.i + 20], self.i))
        self.i = m.end()
        tok = m.group().decode()
        if tok.lstrip("-").lower().startswith("0x"):
            return int(tok, 16)
        if tok in ("inf", "-inf", "nan"):
            return float(tok)
        try:
            return int(tok)
        except ValueError:
            return float(tok)

    def table(self):
        self.i += 1  # '{'
        t = LuaTable()
        n = 1
        b = self.b
        while True:
            self.ws()
            c = b[self.i:self.i + 1]
            if c == b"}":
                self.i += 1
                return t
            if c == b"[":
                self.i += 1
                k = self.value()
                self.expect(b"]")
                self.expect(b"=")
                t[k] = self.value()
            else:
                m = _NAME.match(b, self.i)
                if m and m.group() not in (b"true", b"false", b"nil") \
                        and _WS.match(b, m.end()).end() < len(b) \
                        and b[_WS.match(b, m.end()).end():][:1] == b"=":
                    self.i = m.end()
                    self.expect(b"=")
                    t[m.group()] = self.value()
                else:
                    t[n] = self.value()
                    n += 1
            self.ws()
            if b[self.i:self.i + 1] in (b",", b";"):
                self.i += 1


def parse_savedvariables(buf, only=None):
    """Parse a whole SavedVariables file (bytes). Returns {b'NAME': value}.

    ``only``: optional set of global names (bytes) to keep; others are still
    parsed (to find where they end) but discarded.
    """
    p = _Parser(buf)
    out = {}
    while True:
        p.ws()
        if p.i >= len(buf):
            return out
        m = _NAME.match(buf, p.i)
        if not m:
            raise ValueError("expected global name at byte %d" % p.i)
        p.i = m.end()
        p.expect(b"=")
        v = p.value()
        if only is None or m.group() in only:
            out[m.group()] = v
