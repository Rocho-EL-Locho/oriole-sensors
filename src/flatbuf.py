"""flatbuf.py: a small FlatBuffers writer and reader without third-party packages (used by usf.py on the phone).

The writer builds back to front like Google's FlatBufferBuilder and therefore produces the same bytes as libusf.so
(checked with conformance/). Only what USF needs is supported: tables with scalars, byte vectors, u32 vectors and
vectors of tables.
"""
import struct

SIZE = {"b": 1, "B": 1, "h": 2, "H": 2, "i": 4, "I": 4, "f": 4, "q": 8, "Q": 8}


class FlatBufferError(ValueError):
    """The message is not a valid FlatBuffer (or too short)."""


class Builder:
    def __init__(self):
        self.b = b""            # finished content, new parts are prepended
        self.minalign = 1
        self.vtables = []       # (bytes, offset from the end) to reuse identical vtables
        self.fields = None

    def _align(self, n, length=0):
        self.minalign = max(self.minalign, n)
        self.b = b"\0" * (-(len(self.b) + length) % n) + self.b

    def _scalar(self, fmt, value):
        self._align(SIZE[fmt])
        self.b = struct.pack("<" + fmt, value) + self.b
        return len(self.b)

    def _offset(self, target):
        self._align(4)
        return self._scalar("I", len(self.b) - target + 4)

    # --- vectors (create them before the table that refers to them); return value = offset from the end
    def bytes(self, data):
        self._align(4, len(data))
        self.b = bytes(data) + self.b
        return self._scalar("I", len(data))

    def string(self, s):
        """A string as USF encodes it: a byte vector with a terminating NUL."""
        return self.bytes(s.encode() + b"\0")

    def u32s(self, values):
        self._align(4, 4 * len(values))
        self.b = struct.pack("<%dI" % len(values), *values) + self.b
        return self._scalar("I", len(values))

    def offsets(self, targets):
        self._align(4, 4 * len(targets))
        for t in reversed(targets):
            self._offset(t)
        return self._scalar("I", len(targets))

    # --- table: table([(field number, format, value), …]); format "o" = offset of a vector, value None = leave out
    def table(self, fields):
        start = len(self.b)
        places = []
        for nr, fmt, value in fields:
            if value is None:
                continue
            places.append((nr, self._offset(value) if fmt == "o" else self._scalar(fmt, value)))
        end = self._scalar("i", 0)
        count = max([nr for nr, _ in places], default=-1) + 1
        vt = [0] * count
        for nr, place in places:
            vt[nr] = end - place
        raw = struct.pack("<%dH" % (2 + count), 4 + 2 * count, end - start, *vt)
        for old, place in self.vtables:
            if old == raw:
                break
        else:
            self.b = raw + self.b
            place = len(self.b)
            self.vtables.append((raw, place))
        p = len(self.b) - end
        self.b = self.b[:p] + struct.pack("<i", place - end) + self.b[p + 4:]
        return end

    def finish(self, root):
        self._align(self.minalign, 4)
        self._offset(root)
        return self.b


class Table:
    """Read access to a table; missing fields return the default value."""

    def __init__(self, buf, pos=None):
        self.p = buf
        try:
            self.pos = struct.unpack_from("<I", buf, 0)[0] if pos is None else pos
            self.vt = self.pos - struct.unpack_from("<i", buf, self.pos)[0]
            if not 0 <= self.vt < len(buf):
                raise FlatBufferError("vtable outside the message")
            self.vtlen = struct.unpack_from("<H", buf, self.vt)[0]
            if self.vtlen < 4 or self.vt + self.vtlen > len(buf):
                raise FlatBufferError("vtable cut off")
        except struct.error as e:
            raise FlatBufferError("message too short") from e

    def _field(self, nr):
        o = 4 + 2 * nr
        if o + 2 > self.vtlen:
            return 0
        w = struct.unpack_from("<H", self.p, self.vt + o)[0]
        return self.pos + w if w else 0

    def scalar(self, nr, fmt, default=0):
        o = self._field(nr)
        if not o:
            return default
        try:
            return struct.unpack_from("<" + fmt, self.p, o)[0]
        except struct.error as e:
            raise FlatBufferError("field %d outside the message" % nr) from e

    def _vector(self, nr, width):
        o = self._field(nr)
        if not o:
            return None
        try:
            v = o + struct.unpack_from("<I", self.p, o)[0]
            n = struct.unpack_from("<I", self.p, v)[0]
        except struct.error as e:
            raise FlatBufferError("vector %d outside the message" % nr) from e
        if v + 4 + n * width > len(self.p):
            raise FlatBufferError("vector %d cut off" % nr)
        return v + 4, n

    def bytes(self, nr):
        v = self._vector(nr, 1)
        return self.p[v[0]:v[0] + v[1]] if v else None

    def string(self, nr):
        b = self.bytes(nr)
        return None if b is None else b.split(b"\0")[0].decode(errors="replace")

    def u32s(self, nr):
        v = self._vector(nr, 4)
        return list(struct.unpack_from("<%dI" % v[1], self.p, v[0])) if v else []

    def tables(self, nr):
        v = self._vector(nr, 4)
        if not v:
            return []
        return [Table(self.p, o + struct.unpack_from("<I", self.p, o)[0])
                for o in range(v[0], v[0] + 4 * v[1], 4)]
