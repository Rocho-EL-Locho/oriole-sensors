#!/usr/bin/env python3
"""Tests for oriole-sensors: the whole service on a private D-Bus (needs dbus-daemon) with a fake AoC and a fake polkit;
with USF_SERVER (conformance/check.sh) also the loading against Google's server."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

H = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(H, "..", "src")
sys.path[:0] = [SRC, H]
import ambient_light  # noqa: E402
import test_usf  # noqa: E402
import usf  # noqa: E402
from flatbuf import Builder, Table  # noqa: E402
from gi.repository import Gio, GLib  # noqa: E402

sys.dont_write_bytecode = True


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), os.path.join(SRC, name))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(m)
    return m


svc = load_script("oriole-sensors")

SCRIPT = "?+0x30000:0xFFFF0000\n+/dev/lsm6dsr/0\nbus_name=i3c0\n+/dev/ftm5/0\nbus_name=spi0\n"


class SensorAoc(test_usf.FakeAoc):
    """Fake AoC with an orientation sensor (type 0x10, handle 54, subscription 7), a light sensor (type 0x30, handle 39,
    subscription 8), a proximity sensor (type 3, handle 23, subscription 9) and an accelerometer (type 1, handle 11, subscription 6)."""

    def __init__(self, loaded=False):
        super().__init__()
        self.r, self.w = os.pipe()
        self.fd = [self.r]
        self.reg = {"/": {"loaded": "1"} if loaded else {}}
        self.scripts, self.on, self.started = [], set(), None

    def respond(self, *a, **k):
        super().respond(*a, **k)
        os.write(self.w, b".")

    def send(self, n, non_wakeup=False):
        a = Table(Table(n).bytes(1))
        kind, nr, t = a.scalar(0, "i"), a.scalar(1, "i"), Table(a.bytes(3)) if a.bytes(3) else None
        b = Builder()
        if kind == usf.REG_READ:
            p = [b.table([(0, "o", b.string(x)), (1, "o", b.string(y))]) for x, y in self.reg.get(t.string(0), {}).items()]
            v = b.offsets(p) if p else None
            self.respond(kind, nr, b.finish(b.table([(0, "o", v)])))
        elif kind == usf.REG_SET:
            self.reg.setdefault(t.string(0), {}).update({p.string(0): p.string(1) for p in t.tables(1)})
            self.respond(kind, nr)
        elif kind == usf.REG_SCRIPT:
            self.scripts.append(t.string(0))
            self.respond(kind, nr)
        elif kind == usf.SENSOR_LIST:
            v = b.u32s([11, 23, 39, 54])
            self.respond(kind, nr, b.finish(b.table([(0, "o", v)])))
        elif kind == usf.SENSOR_INFO:
            v = b.string("Sensor")
            self.respond(kind, nr, b.finish(b.table([(0, "o", v), (1, "i", {54: 0x10, 39: 0x30, 23: 3, 11: 1}[a.scalar(2, "i")])])))
        elif kind == usf.START:
            h = a.scalar(2, "i")
            self.on.add(h)
            self.started = (h, non_wakeup, t.scalar(0, "i"))
            self.respond(kind, nr, usf.with_u32({54: 7, 39: 8, 23: 9, 11: 6}[h]))
        elif kind == usf.STOP:
            self.on.discard(a.scalar(2, "i"))
            self.respond(kind, nr)
        else:
            super().send(n, non_wakeup)

    def rotate(self, value, sub=7, kind=0x10):
        self.post.append((1, usf.envelope(usf.SAMPLES, struct.pack("<4IQf", 1, 1, sub, 1 << 26 | 1 << 16 | kind, 5, value))))
        os.write(self.w, b".")

    def shine(self, lux):
        self.rotate(lux, sub=8, kind=0x30)

    def lie(self, x, y, z):
        self.post.append((1, usf.envelope(usf.SAMPLES, struct.pack("<4IQ3f", 1, 1, 6, 3 << 26 | 1 << 16 | 1, 5, x, y, z))))
        os.write(self.w, b".")

    def approach(self, cm):
        self.rotate(cm, sub=9, kind=3)

    def read(self, timeout):
        out = super().read(timeout)
        if out and not self.post:
            os.set_blocking(self.r, False)
            with contextlib.suppress(BlockingIOError):
                os.read(self.r, 65536)
        return out


POLKIT = """
import sys
from gi.repository import Gio, GLib
x = Gio.DBusNodeInfo.new_for_xml('''<node><interface name="org.freedesktop.PolicyKit1.Authority">
<method name="CheckAuthorization"><arg type="(sa{sv})" direction="in"/><arg type="s" direction="in"/>
<arg type="a{ss}" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
<arg type="(bba{ss})" direction="out"/></method></interface></node>''')
def call(b, s, p, i, m, w, r):
    r.return_value(GLib.Variant('((bba{ss}))', ((sys.argv[1] == 'yes' and w.unpack()[1] == 'net.hadess.SensorProxy.claim-sensor', False, {}),)))
b = Gio.bus_get_sync(Gio.BusType.SYSTEM)
b.register_object('/org/freedesktop/PolicyKit1/Authority', x.interfaces[0], call, None, None)
Gio.bus_own_name_on_connection(b, 'org.freedesktop.PolicyKit1', 0, lambda *_: print('up', flush=True), None)
GLib.MainLoop().run()
"""


class OnTheBus(unittest.TestCase):
    def setUp(self):
        self.bus = Gio.TestDBus.new(Gio.TestDBusFlags.NONE)
        self.bus.up()
        self.addCleanup(self.bus.stop)
        self.address = self.bus.get_bus_address()

    def service(self, aoc, allowed=True):
        env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=self.address)
        p = subprocess.Popen([sys.executable, "-c", POLKIT, "yes" if allowed else "no"], env=env, stdout=subprocess.PIPE)
        self.addCleanup(lambda: (p.kill(), p.communicate()))
        self.assertEqual(p.stdout.readline(), b"up\n")
        k = usf.Client(aoc)
        orientation, light, proximity, tilt = svc.Orientation(k), svc.Light(k), svc.Proximity(k), svc.Tilt(k)
        self.assertEqual(tilt.find(), "Accelerometer handle 11")
        self.assertEqual((orientation.find(), light.find(), proximity.find()),
                         ("Orientation sensor handle 54", "Light sensor handle 39", "Proximity sensor handle 23"))
        d = svc.Service(k, orientation, light, proximity, tilt)
        d.start(self.connection())
        f = threading.Thread(target=d.loop.run, daemon=True)
        f.start()
        self.addCleanup(lambda: (d.loop.quit(), f.join(5)))
        return d

    def connection(self):
        fl = Gio.DBusConnectionFlags
        return Gio.DBusConnection.new_for_address_sync(
            self.address, fl.AUTHENTICATION_CLIENT | fl.MESSAGE_BUS_CONNECTION, None, None)

    def call(self, b, method, *a, interface=svc.INTERFACE, sig=None):
        return b.call_sync(svc.NAME, svc.PATH, interface, method, GLib.Variant(sig, a) if sig else None, None,
                           Gio.DBusCallFlags.NONE, 5000, None)

    def prop(self, b, name="AccelerometerOrientation"):
        return self.call(b, "Get", svc.INTERFACE, name, interface="org.freedesktop.DBus.Properties", sig="(ss)").unpack()[0]

    def wait(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timeout")
            time.sleep(0.01)

    def test_rotation_arrives(self):
        aoc, out = SensorAoc(), io.StringIO()
        with contextlib.redirect_stdout(out):
            self.service(aoc)
            one, two = self.connection(), self.connection()
            self.assertEqual(self.prop(one), "undefined")
            self.assertFalse(aoc.on)                        # nothing runs without a claim
            self.call(one, "ClaimAccelerometer")
            self.call(one, "ClaimAccelerometer")            # twice counts once
            self.assertEqual(aoc.started, (54, True, usf.ON_CHANGE))
            for n, expected in ((1, "right-up"), (3, "left-up"), (2, "bottom-up"), (0, "normal")):
                aoc.rotate(n)
                self.wait(lambda: self.prop(one) == expected)
            aoc.rotate(1, sub=99)                           # someone else's subscription
            aoc.rotate(9)                                   # unknown value
            self.call(two, "ClaimAccelerometer")
            self.assertEqual(self.prop(one), "normal")
            self.call(one, "ReleaseAccelerometer")
            self.assertEqual(aoc.on, {54})
            two.close_sync(None)                            # a client disappears without releasing
            self.wait(lambda: not aoc.on)
            self.call(one, "ReleaseAccelerometer")          # releasing more than once does no harm

    def test_tilt(self):
        aoc, heard = SensorAoc(), []
        context = GLib.MainContext.new()
        with contextlib.redirect_stdout(io.StringIO()):
            self.service(aoc)
            context.push_thread_default()
            self.addCleanup(context.pop_thread_default)
            one, two = self.connection(), self.connection()
            one.signal_subscribe(None, "org.freedesktop.DBus.Properties", "PropertiesChanged", svc.PATH, None, 0, lambda *a: heard.append(a[5].unpack()[1]))
            self.call(two, "ClaimAccelerometer")            # KWin: does not start it
            self.assertEqual((aoc.on, self.prop(one, "AccelerometerTilt")), ({54}, "undefined"))
            self.call(one, "Claim", interface=svc.TILT)
            self.assertEqual((aoc.on, aoc.started), ({11, 54}, (11, True, usf.CONTINUOUS)))
            for xyz, expected in (((0, 0, 9.8), "face-up"), ((0.3, 9.6, 1), "vertical"), ((0, 6.9, 6.9), "tilted-up"),
                                  ((0, -7, -6.8), "tilted-down"), ((0.5, -0.4, -9.7), "face-down")):
                aoc.lie(*xyz)
                self.wait(lambda: self.prop(one, "AccelerometerTilt") == expected)
            aoc.lie(0, 0, 25)                               # shaken: not a position
            aoc.lie(0, 0, 0.2)                              # falling
            time.sleep(0.2)
            self.assertEqual(self.prop(one, "AccelerometerTilt"), "face-down")
            self.wait(lambda: context.iteration(False) or len(heard) >= 5)
            self.assertEqual(heard[-1], {"AccelerometerTilt": "face-down"})
            self.call(one, "Release", interface=svc.TILT)
            self.assertEqual((aoc.on, self.prop(one, "AccelerometerTilt")), ({54}, "undefined"))

    def test_reports_ready_only_with_the_bus_name(self):
        with tempfile.TemporaryDirectory() as d, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.bind(d + "/notify")
            s.settimeout(5)
            os.environ["NOTIFY_SOCKET"] = d + "/notify"
            self.addCleanup(os.environ.pop, "NOTIFY_SOCKET", None)
            self.service(SensorAoc())
            self.assertEqual(s.recv(64), b"READY=1")
            self.assertEqual(self.prop(self.connection()), "undefined")

    def test_signal_only_to_clients(self):
        aoc, heard = SensorAoc(), {"client": [], "other": []}
        context = GLib.MainContext.new()
        with contextlib.redirect_stdout(io.StringIO()):
            self.service(aoc)
            context.push_thread_default()
            self.addCleanup(context.pop_thread_default)
            b = {n: self.connection() for n in heard}
            for n in heard:
                b[n].signal_subscribe(None, "org.freedesktop.DBus.Properties", "PropertiesChanged", svc.PATH, None, 0,
                                      lambda *a, n=n: heard[n].append(a[5].unpack()))
            self.call(b["client"], "ClaimAccelerometer")
            aoc.rotate(3)
            self.wait(lambda: context.iteration(False) or heard["client"])
            for _ in range(20):
                context.iteration(False)
        self.assertEqual(heard, {"client": [(svc.INTERFACE, {"AccelerometerOrientation": "left-up"}, [])], "other": []})

    def test_light_and_orientation_independent(self):
        aoc, out = SensorAoc(), io.StringIO()
        with contextlib.redirect_stdout(out):
            d = self.service(aoc)
            b = self.connection()
            self.assertTrue(self.prop(b, "HasAmbientLight"))
            self.assertEqual(self.prop(b, "LightLevelUnit"), "lux")
            self.call(b, "ClaimLight")
            self.assertEqual(aoc.started, (39, True, usf.ON_CHANGE))
            with self.assertRaises(GLib.Error):             # no value yet: an error instead of 0 lux (KWin would dim)
                self.prop(b, "LightLevel")
            aoc.shine(8.4)
            self.wait(lambda: d.sent.get("LightLevel"))
            self.assertEqual(self.prop(b, "LightLevel"), 8.4)
            aoc.shine(9.5)                                  # within the thresholds
            self.call(b, "ClaimAccelerometer")
            self.assertEqual(aoc.on, {39, 54})
            aoc.rotate(3)
            self.wait(lambda: self.prop(b) == "left-up")
            self.assertEqual(self.prop(b, "LightLevel"), 8.4)
            aoc.shine(3000)                                 # 2 s lead > 1 s debounce: reported at once
            self.wait(lambda: self.prop(b, "LightLevel") == 3000)
            self.call(b, "ReleaseLight")
            self.assertEqual(aoc.on, {54})
            self.assertIsNone(d.sensors["Light"].timer)
            self.call(b, "ClaimLight")                      # switched on again: the old value no longer counts
            with self.assertRaises(GLib.Error):
                self.prop(b, "LightLevel")
        self.assertIn("Light sensor on", out.getvalue())

    def test_proximity(self):
        aoc = SensorAoc()
        with contextlib.redirect_stdout(io.StringIO()):
            self.service(aoc)
            b = self.connection()

            def near():
                return self.prop(b, "ProximityNear")
            self.assertTrue(self.prop(b, "HasProximity"))
            self.assertFalse(near())
            self.call(b, "ClaimProximity")
            self.assertEqual(aoc.started, (23, True, usf.ON_CHANGE))
            aoc.approach(0)
            self.wait(near)
            aoc.approach(5)                                 # away briefly: does not count yet
            time.sleep(0.1)
            aoc.approach(0)
            time.sleep(0.3)
            self.assertTrue(near())
            start = time.monotonic()
            aoc.approach(5)
            self.wait(lambda: not near())
            self.assertGreater(time.monotonic() - start, 0.2)
            aoc.approach(0)
            self.wait(near)
            self.call(b, "ReleaseProximity")                # off: the next call starts with "far"
            self.assertFalse(aoc.on)
            self.assertFalse(near())

    def test_sunlight_mode(self):
        aoc, out = SensorAoc(), io.StringIO()
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(out):
            p = t + "/sunlight"

            def level():
                with open(p) as f:
                    return f.read()
            with open(p, "w") as f:
                f.write("-")
            self.addCleanup(setattr, svc, "SUNLIGHT", svc.SUNLIGHT)
            self.addCleanup(setattr, svc, "SUNLIGHT_RETRY", svc.SUNLIGHT_RETRY)
            svc.SUNLIGHT, svc.SUNLIGHT_RETRY = (t + "/missing", p), 0.3
            d = self.service(aoc)
            b = self.connection()
            self.call(b, "ClaimLight")
            aoc.shine(12000)                                # the first value counts at once
            self.wait(lambda: level() == "3931")
            with open(p, "w") as f:                         # the panel ended it (time limit)
                f.write("0")
            self.wait(lambda: level() == "3931")            # requested again later
            self.call(b, "ReleaseLight")                    # display off
            self.wait(lambda: level() == "0")
            self.assertIsNone(d.sensors["Light"].sunlight_timer)
            self.call(b, "ClaimLight")
            aoc.shine(9000)
            self.wait(lambda: d.sent.get("LightLevel"))
            self.assertEqual(level(), "0")
        self.assertEqual(out.getvalue().count("Sunlight mode requested"), 1)

    def test_getall_without_light_value(self):
        self.service(SensorAoc())
        everything = self.call(self.connection(), "GetAll", svc.INTERFACE, interface="org.freedesktop.DBus.Properties",
                               sig="(s)").unpack()[0]
        self.assertEqual(everything["AccelerometerOrientation"], "undefined")

    def test_not_authorized(self):
        aoc = SensorAoc()
        self.service(aoc, allowed=False)
        with self.assertRaises(GLib.Error) as e:
            self.call(self.connection(), "ClaimAccelerometer")
        self.assertIn("AccessDenied", e.exception.message)
        self.assertFalse(aoc.on)

    def test_losing_the_aoc_ends_the_service(self):
        aoc = SensorAoc()
        d = self.service(aoc)

        def broken(_timeout):
            raise usf.UsfError("lost the connection to the AoC")
        aoc.read = broken
        os.write(aoc.w, b".")
        self.wait(lambda: d.error)                          # systemd then restarts it


class Controller(unittest.TestCase):
    """ambient_light.py against expectations calculated by hand from AutomaticBrightnessController and HysteresisLevels."""

    def run_for(self, r, t, lux, duration):
        """Report lux every second (like the sensor) for duration seconds and check in between; returns the changes."""
        changes, end = [], t + duration
        due = t
        while t < end - 1e-9:
            old = r.lux, r.reported
            if t >= due - 1e-9:
                r.sample(t, lux)
                due += 1
            else:
                r.check(t)
            if (r.lux, r.reported) != old:
                changes.append((round(t, 2), round(r.lux, 6), round(r.reported, 6)))
            t = round(t + 0.25, 2)
        return changes

    def test_thresholds(self):
        for lux, brighter, darker in ((0, 10, 0), (8.4, 8.4 * 3.039, 8.4 * 0.39), (20, 20 * 1.527, 10),
                                      (3.9, 3.9 * 4.666, 3.9 * 0.334), (5000, 6100, 5000 * 0.717), (1, 11, 0)):
            h, d = ambient_light.thresholds(lux)
            self.assertAlmostEqual(h, brighter)
            self.assertAlmostEqual(d, darker)

    def test_brighter_after_one_second(self):
        r = ambient_light.AmbientLight()
        self.assertEqual(self.run_for(r, 0, 10, 10), [(0, 10, 10)])
        self.assertEqual(self.run_for(r, 10, 1000, 5), [(11.0, 1000, 1000)])

    def test_darker_after_four_seconds(self):
        r = ambient_light.AmbientLight()
        self.run_for(r, 0, 1000, 10)
        # the slow average drops below the threshold 1000 * 0.620 after just over 1 s; the debounce time decides
        self.assertEqual(self.run_for(r, 10, 10, 8), [(14.0, 10, 10)])

    def test_sunlight_level(self):
        self.assertEqual([ambient_light.sunlight_level(x) for x in (None, 0, 9999)], [0, 0, 0])
        self.assertEqual(ambient_light.sunlight_level(10000), round(2048 + 200 / 250 * 2047))      # 750 nits
        self.assertEqual([ambient_light.sunlight_level(x) for x in (14000, 20000, 1e6)], [4095] * 3)   # at most 800 nits

    def test_short_shadow_does_not_count(self):
        r = ambient_light.AmbientLight()
        self.run_for(r, 0, 1000, 10)
        self.assertEqual(self.run_for(r, 10, 10, 3), [])
        self.assertEqual(self.run_for(r, 13, 1000, 10), [])

    def test_lead_reports_early_and_takes_it_back(self):
        r = ambient_light.AmbientLight(2.0)
        self.run_for(r, 0, 1000, 10)
        self.assertEqual(self.run_for(r, 10, 10, 3), [(12.0, 1000, 10)])       # announced 2 s before the change
        self.assertEqual(self.run_for(r, 13, 1000, 3), [(13.0, 1000, 1000)])   # the change did not happen
        self.assertEqual(self.run_for(r, 16, 10, 5), [(18.0, 1000, 10), (20.0, 10, 10)])

    def test_only_changes_from_the_sensor(self):
        r = ambient_light.AmbientLight()
        self.assertIsNone(r.sample(0, 100))                 # steady: no timer needed
        self.assertEqual(r.sample(60, 5), ambient_light.RATE)   # one single sample, nothing after it
        t = 60
        while r.lux == 100:
            t += ambient_light.RATE
            delay = r.check(t)
        self.assertEqual((t, r.lux, delay), (64, 5, None))


class Loading(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        for n, t in (("registry/a.reg", SCRIPT), ("registry/b.reg", "?+0x99999\n+/dev/wrong\n"),
                     ("registry/append/c.reg", "+/dev/motionstate/0\nname=x\n"), ("cal/d.reg", "+/fac_cal/dev/x\na=1\n")):
            os.makedirs(os.path.dirname(os.path.join(self.d.name, n)), exist_ok=True)
            with open(os.path.join(self.d.name, n), "w") as f:
                f.write(t)
        old = usf.device_id
        usf.device_id = lambda: (0x36100, 0)
        self.addCleanup(setattr, usf, "device_id", old)

    def load(self, aoc, **k):
        with contextlib.redirect_stdout(io.StringIO()):
            return svc.load_registry(usf.Client(aoc), self.d.name + "/registry", self.d.name + "/cal", **k)

    def test_order_and_touch(self):
        aoc = SensorAoc()
        self.assertTrue(self.load(aoc))
        self.assertEqual([s.split("+/")[1].split("\n")[0] for s in aoc.scripts],
                         ["dev/lsm6dsr/0", "dev/motionstate/0", "fac_cal/dev/x"])
        self.assertNotIn("ftm5", "".join(aoc.scripts))
        self.assertEqual(aoc.reg["/"]["loaded"], "1")

    def test_already_loaded(self):
        aoc = SensorAoc(loaded=True)
        self.assertTrue(self.load(aoc))
        self.assertEqual(aoc.scripts, [])

    def test_without_scripts_only_the_mark(self):
        aoc, waited = SensorAoc(), []
        os.unlink(self.d.name + "/registry/a.reg")
        os.unlink(self.d.name + "/registry/append/c.reg")
        self.assertFalse(self.load(aoc, wait=waited.append))
        self.assertEqual((aoc.scripts, waited, aoc.reg["/"]["loaded"]), ([], [30], "1"))

    @unittest.skipUnless(os.environ.get("USF_SERVER") and os.path.isdir(test_usf.STOCK), "only with conformance/check.sh")
    def test_against_google(self):
        s = test_usf.Server()
        self.addCleanup(s.end)
        k = usf.Client(s)
        # Google's library hangs on a PC as soon as "loaded" is set (start-up stages are missing) – only check loading
        k.reg_set = lambda *a, **w: None
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(svc.load_registry(k, test_usf.STOCK, self.d.name + "/cal"))
        self.assertIn("3 scripts", out.getvalue())
        self.assertEqual(k.reg_read("/dev/lsm6dsr/0")[0]["bus_name"], "i3c0")
        self.assertEqual(k.reg_read("/fac_cal/dev/x")[0], {"a": "1"})


if __name__ == "__main__":
    unittest.main()
