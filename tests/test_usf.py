#!/usr/bin/env python3
"""Tests for usf.py. By default only the parts that need no AoC; with USF_SERVER=<start command> (set by
conformance/check.sh) also against Google's USF server from libusf.so."""
import contextlib
import io
import os
import shlex
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

H = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(H, "..", "src"))
import usf  # noqa: E402
from flatbuf import Builder, FlatBufferError, Table  # noqa: E402

# Google's registry scripts (/vendor/etc/sensors/registry from the stock image), proprietary and not in this repository
STOCK = os.environ.get("USF_STOCK_REGISTRY", "")
EXAMPLE = """# comment
?+0x30000:0xFFFF0000
?-0x32000:0xFFFFF000
+/dev/one/0
bus=i2c0   # note
+/dev/ftm5/0
bus_name=spi0
+/vsc
single_tap_enable=1
long_press_enable=1
quick_pick_up_enable=1
+/
reg_script=example.reg
+/tbn
tbn_mode=1
+/dev/ftm5x
name=stays
"""


def parse_locally(text):
    """Independent script reader for the comparison with Google's registry: {node: {name: value}}."""
    tree, node = {}, None
    for z in text.splitlines():
        z = z.split("#")[0].strip()
        if z.startswith("+"):
            node = z[1:]
            tree.setdefault(node, {})
        elif z and z[0] not in "?&":
            n, w = z.split("=", 1)
            tree[node][n] = w
    return tree


class WithoutAoc(unittest.TestCase):
    def test_flatbuffer_round_trip(self):
        b = Builder()
        t, v = b.string("café"), b.u32s([1, 2, 0xFFFFFFFF])
        n = b.finish(b.table([(0, "o", t), (2, "o", v), (3, "q", -5), (4, "B", 1), (6, "f", 0.5)]))
        a = Table(n)
        self.assertEqual((a.string(0), a.bytes(1), a.u32s(2), a.scalar(3, "q"), a.scalar(4, "B"), a.scalar(5, "i", 9),
                          a.scalar(6, "f"), a.scalar(40, "i")), ("café", None, [1, 2, 0xFFFFFFFF], -5, 1, 9, 0.5, 0))

    def test_broken_messages_raise(self):
        n = usf.request(usf.GET_SERVER, 1, 1, usf.with_vector(b"x" * 16))
        for length in range(len(n)):
            with contextlib.suppress(FlatBufferError):
                Table(n[:length]).bytes(1)
        with self.assertRaises(FlatBufferError):
            Table(b"\xff" * 16)

    def test_samples(self):
        raw = struct.pack("<4I", 1, 7, 42, 3 << 26 | 2 << 16 | 1)
        raw += struct.pack("<Q3f", 3 << 60 | 123456789, 0.5, -1, 9.75) + struct.pack("<Q3f", 223456789, 1, 2, 3)
        self.assertEqual(usf.parse_samples(raw), (7, 42, 1, [(123456789, 3, (0.5, -1, 9.75)), (223456789, 0, (1, 2, 3))]))
        for broken in (raw[:-1], raw[:8], struct.pack("<I", 2) + raw[4:]):
            with self.assertRaises(FlatBufferError):
                usf.parse_samples(broken)

    def test_touch_protection(self):
        text, changes = usf.without_touch(EXAMPLE)
        b = parse_locally(text)
        self.assertEqual(set(b), {"/dev/one/0", "/vsc", "/", "/dev/ftm5x"})
        self.assertEqual(b["/vsc"], {"single_tap_enable": "0", "long_press_enable": "0", "quick_pick_up_enable": "1"})
        self.assertEqual(len(changes), 4)
        self.assertEqual(usf.without_touch(text), (text, []))

    def test_filter(self):
        for cdt, expected in ((0x30000, True), (0x34100, True), (0x32110, False), (0x40000, False), (0, False)):
            self.assertEqual(usf.matches(EXAMPLE, cdt, 0), expected, hex(cdt))
        self.assertTrue(usf.matches("+/x\na=1\n", 0, 0))

    def test_device_id(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(d + "/plat")
            os.makedirs(d + "/config")
            for n, w in (("product", 3), ("stage", 4), ("major", 1), ("minor", 0), ("variant", 2)):
                with open("%s/plat/%s" % (d, n), "wb") as f:
                    f.write(w.to_bytes(4, "big"))
            with open(d + "/config/pcbcfg", "wb") as f:
                f.write(b"MLB-12\0")
            self.assertEqual(usf.device_id(d), (0x34102, 12))
        self.assertEqual(usf.device_id("/does/not/exist"), (0, 0))


class ChannelDriver(unittest.TestCase):
    def test_lengths_like_aoc_channel_dev(self):
        """write() and read() of the channel driver count the 4-byte channel number (seen on the phone)."""
        k = usf.AocChannel.__new__(usf.AocChannel)
        k.fd = [100, 101]
        n = usf.envelope(usf.RESPONSE, usf.with_u32(5))
        with mock.patch("os.write", side_effect=lambda fd, d: len(d) + 4) as w:
            k.send(n, True)
            self.assertEqual(w.call_args[0], (101, n))
        with mock.patch("os.write", side_effect=lambda fd, d: len(d) - 1), self.assertRaises(usf.UsfError):
            k.send(n)
        with mock.patch("select.select", return_value=([101], [], [])), \
                mock.patch("os.read", return_value=n + b"\xde\xad\xbe\xef"):
            channel, d = k.read(1)[0]
        self.assertEqual((channel, Table(Table(d).bytes(1)).scalar(0, "I")), (1, 5))


class FakeAoc:
    """Smallest AoC stand-in for the "sample" command: one accelerometer, two samples after the start."""

    def __init__(self, batched=False):
        self.post, self.started, self.stopped, self.batched = [], None, None, batched

    def respond(self, kind, nr, payload=None, error=None):
        b = Builder()
        v = None if payload is None else b.bytes(payload)
        n = usf.envelope(usf.RESPONSE, b.finish(b.table([(3, "o", v), (0, "i", kind), (1, "i", nr), (2, "i", error)])))
        self.post += [(0, t) for t in usf.fragment(n, 80)]          # responses deliberately in fragments

    def send(self, n, non_wakeup=False):
        a = Table(Table(n).bytes(1))
        kind, nr, handle = a.scalar(0, "i"), a.scalar(1, "i"), a.scalar(2, "i")
        t = Table(a.bytes(3)) if a.bytes(3) else None
        if kind == usf.GET_SERVER:
            self.respond(kind, nr, usf.with_u32(2))
        elif kind == usf.SENSOR_LIST:
            b = Builder()
            v = b.u32s([9])
            self.respond(kind, nr, b.finish(b.table([(0, "o", v)])))
        elif kind == usf.SENSOR_INFO:
            b = Builder()
            name, vendor, path = b.string("LSM6DSR Accelerometer"), b.string("STMicro"), b.string("/dev/lsm6dsr/0/accel")
            self.respond(kind, nr, b.finish(b.table([(0, "o", name), (1, "i", 1), (2, "f", 156.9), (3, "q", 2500000),
                                                     (7, "o", vendor), (8, "B", 1), (9, "f", 0.00479),
                                                     (10, "o", path)])))
        elif kind == usf.START:
            self.started = (handle, non_wakeup, t.scalar(0, "i"), t.scalar(1, "q"), t.scalar(3, "B"), t.scalar(5, "B"))
            self.respond(kind, nr, usf.with_u32(77))
            for sub, x in ((77, 9.5), (78, 1.0), (77, 9.75)):          # 78 = someone else's subscription, must not show
                m = usf.envelope(usf.SAMPLES, struct.pack("<4IQ3f", 1, 1, sub, 3 << 26 | 1 << 16 | 1, 10**9, 0, 0, x))
                if self.batched:
                    b = Builder()
                    e = b.table([(0, "o", b.bytes(m))])
                    v = b.offsets([e])
                    m = usf.envelope(usf.BATCH, b.finish(b.table([(0, "o", v)])))
                self.post.append((1, m))
        elif kind == usf.STOP:
            self.stopped = t.scalar(0, "I")
            self.respond(kind, nr)

    def read(self, timeout):
        if not self.post:
            time.sleep(min(timeout, 0.02))
            return []
        return [self.post.pop(0)]

    def close(self):
        pass


class Sample(unittest.TestCase):
    def test_sample(self):
        for batched in (False, True):
            f, out = FakeAoc(batched), io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(usf.main(["sample", "accelerometer", "--rate", "1000", "--duration", "0.1"], f), 0)
            self.assertEqual(f.started, (9, True, 1, 2500000, 1, 1))       # rate limited to the sensor's minimum
            self.assertEqual(f.stopped, 77)
            self.assertIn("2 samples", out.getvalue())
            self.assertIn("9.75000", out.getvalue())
            self.assertNotIn(" 1.00000\n", out.getvalue())

    def test_unknown_sensor(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(usf.main(["sample", "doesnotexist"], FakeAoc()), 1)
        self.assertIn("doesnotexist", err.getvalue())

    def test_sensors(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(usf.main(["sensors"], FakeAoc()), 0)
        self.assertIn("LSM6DSR Accelerometer", out.getvalue())
        self.assertIn("400.0", out.getvalue())
        self.assertIn("156.9", out.getvalue())

    def test_already_loaded(self):
        class Loaded(FakeAoc):
            def send(self, n, non_wakeup=False):
                a = Table(Table(n).bytes(1))
                if a.scalar(0, "i") != usf.REG_READ:
                    return super().send(n)
                b = Builder()
                p = b.table([(0, "o", b.string("loaded")), (1, "o", b.string("1"))])
                v = b.offsets([p])
                self.respond(usf.REG_READ, a.scalar(1, "i"), b.finish(b.table([(0, "o", v)])))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(usf.main(["load", __file__, "--cdt", "1"], Loaded()), 1)
        self.assertIn("already", err.getvalue())


class Server:
    """Channel to the test program conformance/usf-server.c (same interface as usf.AocChannel)."""

    def __init__(self):
        self.p = subprocess.Popen(shlex.split(os.environ["USF_SERVER"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)
        z = b""
        while b"ready" not in z:
            z = self.p.stderr.readline()
            if not z:
                raise RuntimeError("usf-server does not start")
        os.set_blocking(self.p.stdout.fileno(), False)
        os.set_blocking(self.p.stderr.fileno(), False)
        self.rest, self.others = b"", []
        self.lengths = []

    def raw(self, kind, n):
        self.p.stdin.write(struct.pack("<IB", len(n), kind) + n)
        self.p.stdin.flush()

    def send(self, n, non_wakeup=False):
        self.raw(0, n)

    def read(self, timeout):
        deadline, out = time.monotonic() + timeout, []
        while not out and time.monotonic() < deadline:
            d = self.p.stdout.read()
            if not d:
                if self.p.poll() is not None:
                    raise usf.UsfError("usf-server crashed (%s)" % self.p.returncode)
                time.sleep(0.005)
                continue
            self.rest += d
            while len(self.rest) >= 5:
                length, kind = struct.unpack_from("<IB", self.rest)
                if len(self.rest) < 5 + length:
                    break
                n, self.rest = self.rest[5:5 + length], self.rest[5 + length:]
                if kind == 0:
                    self.lengths.append(length)
                    out.append((0, n))
                else:
                    self.others.append((kind, n))
        return out

    def until_status(self):
        """Captured outgoing bytes (kind 2) and the status (kind 1) after a command to the test program."""
        deadline = time.monotonic() + 10
        while not any(a == 1 for a, _ in self.others):
            assert time.monotonic() < deadline, "no answer from the test program"
            self.read(0.05)
        a, self.others = self.others, []
        return [n for kind, n in a if kind == 2], [n[0] for kind, n in a if kind == 1][0]

    def close(self):
        pass

    def end(self):
        self.p.kill()
        self.p.communicate()


@unittest.skipUnless(os.environ.get("USF_SERVER"), "only with conformance/check.sh")
class AgainstGoogle(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.addCleanup(self.s.end)
        self.k = usf.Client(self.s)

    def test_server_and_echo(self):
        h = [self.k.server(u) for u in (usf.UUID_REGISTRY, usf.UUID_SENSORS)]     # only the firmware has the time server
        self.assertEqual(len(set(h)), 2)
        self.assertNotIn(0, h)
        for length in (1, 4, 900, 5000):
            d = bytes(i * 7 & 255 for i in range(length))
            self.assertEqual(self.k.call(usf.ECHO, h[0], usf.with_vector(d)).bytes(0), d)
        self.assertLessEqual(max(self.s.lengths), usf.MAX_MESSAGE)        # 5000 bytes came back in fragments

    def test_unknown_server(self):
        with self.assertRaises(usf.UsfError) as e:
            self.k.server(b"\x55" * 16)
        self.assertEqual(e.exception.code, 7)

    def test_outgoing_bytes_like_google(self):
        self.s.raw(2, usf.UUID_REGISTRY)
        sent, status = self.s.until_status()
        self.assertEqual((status, len(sent)), (0, 1))
        nr = Table(Table(sent[0]).bytes(1)).scalar(1, "i")
        self.assertEqual(usf.request(usf.GET_SERVER, nr, 1, usf.with_vector(usf.UUID_REGISTRY)), sent[0])

    def test_fragmentation_like_google(self):
        for length in (1012, 1013, 1500, 6500):
            n = bytes(i * 13 & 255 for i in range(length))
            self.s.raw(3, n)
            sent, status = self.s.until_status()
            self.assertEqual(status, 0)
            self.assertEqual(usf.fragment(n), sent, length)

    def test_registry(self):
        self.k.reg_set("/probe/a", one=1, two="x y")
        self.k.reg_set("/probe/b")
        self.assertEqual(self.k.reg_read("/probe/a"), ({"one": "1", "two": "x y"}, []))
        self.assertEqual(self.k.reg_read("/probe")[0], {})
        self.assertEqual(sorted(self.k.reg_read("/probe")[1]), ["a", "b"])
        with self.assertRaises(usf.UsfError) as e:
            self.k.reg_read("/missing")
        self.assertEqual(e.exception.code, 7)

    def loaded_by_google(self, text, cdt, mlb=0):
        self.k.reg_set("/", reg_script="none")
        self.k.reg_script(text, cdt, mlb)
        return self.k.reg_read("/")[0]["reg_script"] != "none"

    def test_filter_like_google(self):
        tail = "+/\nreg_script=yes\n+/z\n"
        heads = ["", "?+0x30000:0xFFFF0000\n", "?+0x33110\n", "?+0x33110 0x34100\n", "?-0x33110\n",
                 "?-0x30000:0xFFFF0000\n", "?+0x33110\n?+0x34100\n", "?+0x30000:0xFFFF0000\n?-0x34000:0xFFFFF000\n",
                 "?+0x33110\n&+1\n", "&+1 2\n", "&-1 2\n", "?+0x34100\n&-3\n", "?+0x34100\n?+0x33110\n"]
        texts = [h + tail for h in heads] + [EXAMPLE]
        if os.path.isdir(STOCK):
            texts += [t for _, t in usf.scripts([STOCK])]
        hits = 0
        for t in texts:
            for cdt in (0x30000, 0x31000, 0x32110, 0x33000, 0x33100, 0x33110, 0x34100, 0x35200, 0x40000):
                for mlb in (0, 1, 3):
                    expected = self.loaded_by_google(t, cdt, mlb)
                    self.assertEqual(usf.matches(t, cdt, mlb), expected, (t[:60], hex(cdt), mlb))
                    hits += expected
        self.assertGreater(hits, 50)

    @unittest.skipUnless(os.path.isdir(STOCK), "stock scripts missing (USF_STOCK_REGISTRY)")
    def test_load_with_tool(self):
        """The whole "load" command with Google's oriole scripts, then compare node by node."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(usf.main(["load", STOCK, STOCK + "/append", "--cdt", "0x34100"], self.s), 0, out)
            self.assertEqual(usf.main(["reg", "/dev"], self.s), 0)
        with open(STOCK + "/oriole_dvt.reg") as f:
            expected = parse_locally(usf.without_touch(f.read())[0])
        self.assertGreater(len(expected), 20)
        for node, values in expected.items():
            actual = self.k.reg_read(node)[0]
            self.assertEqual({n: actual.get(n) for n in values}, values, node)
        self.assertEqual(self.k.reg_read("/dev/motionstate/0")[0], {"name": "Motion State"})
        self.assertNotIn("ftm5", self.k.reg_read("/dev")[1])
        self.assertNotIn("tbn", self.k.reg_read("/")[1])
        self.assertFalse(self.k.is_loaded())

    def test_start_request_is_valid(self):
        for n in (usf.start_msg(1, 200000000), usf.start_msg(2, 10**9, 5, False, 3, -1, True, True, True),
                  usf.start_msg(3, 0)):
            self.s.raw(1, Table(usf.request(usf.START, 1, 9, n)).bytes(1))
            self.assertEqual(self.s.until_status()[1], 0)
        self.s.raw(1, Table(usf.request(usf.START, 1, 9, b"\xff" * 24)).bytes(1))      # counter-check
        self.assertEqual(self.s.until_status()[1], 5)

    def test_empty_sensor_list(self):
        self.assertEqual(self.k.sensors(), [])


if __name__ == "__main__":
    unittest.main()
