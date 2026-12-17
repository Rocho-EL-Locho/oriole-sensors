#!/usr/bin/env python3
"""usf.py (installed as oriole-usf): talk to the sensor framework (USF) of the AoC firmware the way Android's sensor HAL
does (sensors.usf.so / libusf.so).

  sudo oriole-usf status                           registry loaded? how many sensors?
  sudo oriole-usf reg [PATH]                       show a registry node with its children (default /)
  sudo oriole-usf load FILE|DIR [--finish]         load registry script(s) like the HAL; --finish sets / loaded=1 afterwards
       oriole-usf check FILE|DIR                   only show what would be loaded (no AoC needed)
  sudo oriole-usf finish                           only set / loaded=1
  sudo oriole-usf sensors                          list the sensors
  sudo oriole-usf sample SENSOR [--rate 5] [--duration 3] [--wakeup]     SENSOR = handle or type name

Touch protection: "load" drops /dev/ftm5 and /tbn and turns off the touch gestures in /vsc, because our kernel lacks the
counterpart of the touch bus hand-over. Only with --with-touch is the script loaded unchanged.
Protocol and evidence (German):
https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/blob/main/docs/e/2026-12-15-sensoren-usf-protokoll.md
Conformance check against Google's code: conformance/check.sh.
"""
import argparse
import os
import re
import select
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from flatbuf import Builder, FlatBufferError, Table  # noqa: E402

DEVICE = "/dev/acd-com.google.usf"
DEVICE_NW = DEVICE + ".non_wake_up"
MAX_MESSAGE = 0x3F4                       # EfwTransportClient: 1012 bytes, larger messages are fragmented

# envelopes (UsfMsg field 0)
REQUEST, RESPONSE, FRAGMENT, BATCH, EVENT, SAMPLES = 1, 2, 3, 4, 5, 9
# requests (UsfMsgReq field 0)
ECHO, GET_SERVER, SENSOR_INFO, SENSOR_LIST = 1, 3, 4, 5
START, STOP, RECONFIGURE, TIME_SYNC, FLUSH = 8, 9, 10, 0xB, 0xE
REG_READ, REG_SET, REG_DELETE, REG_SCRIPT, TIME, REG_AS_SCRIPT = 0x15, 0x16, 0x17, 0x18, 0x19, 0x1B

SERVER_MANAGER = 1                        # fixed handle of the server that names all others by UUID
UUID_REGISTRY = bytes.fromhex("d76a14cc264deea1c6406f8b461682c0")
UUID_SENSORS = bytes.fromhex("6b31cbf0744a14a1d4e8ae8a3e09fc4d")
UUID_TIME = bytes.fromhex("8bb81b18254c299f0a45deb4d8cbc541")

CONTINUOUS, ON_CHANGE, ONE_SHOT = 1, 2, 3
ERRORS = {2: "general error", 5: "malformed message", 6: "out of memory", 7: "not found", 8: "not supported",
          0xB: "not ready", 0xE: "I/O error", 0xF: "invalid argument", 0x13: "already exists"}

# UsfSensorType (sensors.usf.so, usf::Sensor::GetDescription; 0x24, 0x36, 0x42, 0x46 from the phone's sensor list)
TYPES = {1: "accelerometer", 2: "gyroscope", 3: "proximity", 4: "pressure", 5: "pressure temperature",
         6: "magnetometer", 8: "IMU temperature", 9: "ambient light", 0xA: "color", 0xB: "camera vsync",
         0xC: "spectral", 0xD: "flicker", 0xE: "binned brightness", 0xF: "camera lift", 0x10: "device orientation",
         0x11: "device pickup", 0x12: "double twist", 0x13: "front camera light", 0x14: "game rotation vector",
         0x15: "geomagnetic rotation vector", 0x16: "gravity", 0x17: "linear acceleration", 0x18: "orientation",
         0x19: "proximity gated single tap", 0x1A: "proximity gated double tap", 0x1B: "rotation vector",
         0x1C: "significant motion", 0x1D: "step detector", 0x1E: "step counter", 0x1F: "tilt detector",
         0x20: "motion detect", 0x21: "stationary detect", 0x22: "touch gesture", 0x23: "counter",
         0x24: "proximity temperature", 0x36: "ambient light raw", 0x42: "free fall", 0x46: "motion state",
         0x2E: "rear light", 0x30: "auto brightness", 0x33: "proximity gated long press", 0x34: "quick pickup",
         0x44: "proximity for AAD", 0x45: "proximity for voice-calls"}
# reporting mode per type from Android's HAL (…Sensor::PopulateHalSensorInfo, Sensor::Init); everything else continuous
ON_CHANGE_TYPES = {3, 9, 0xA, 0xB, 0xE, 0x10, 0x12, 0x1D, 0x1E, 0x1F, 0x2D, 0x30, 0x35, 0x44, 0x45, 0x52}
ONE_SHOT_TYPES = {0xF, 0x11, 0x19, 0x1A, 0x1C, 0x20, 0x21, 0x22, 0x33, 0x34, 0x37, 0x64}


class UsfError(RuntimeError):
    def __init__(self, what, code=None):
        super().__init__(what if code is None else "%s: error %d (%s)" % (what, code, ERRORS.get(code, "unknown")))
        self.code = code


# --- building messages ----------------------------------------------------------------------------------------------
def envelope(kind, content):
    b = Builder()
    v = b.bytes(content)
    return b.finish(b.table([(1, "o", v), (0, "i", kind)]))


def request(kind, nr, handle, payload=None):
    """UsfMsgReq in an envelope; field order as in UsfReq::SetData/Finish (same bytes as libusf)."""
    b = Builder()
    v = None if payload is None else b.bytes(payload)
    return envelope(REQUEST, b.finish(b.table([(3, "o", v), (1, "i", nr), (0, "i", kind), (2, "i", handle)])))


def fragment(message, limit=MAX_MESSAGE):
    """Split messages above the limit into fragments (UsfTransport::SendFragmentedMsg)."""
    if len(message) <= limit:
        return [message]

    def piece(pos, data):
        b = Builder()
        v = b.bytes(data)
        return envelope(FRAGMENT, b.finish(b.table(
            [(3, "o", v), (0, "i", 1), (1, "i", len(message)), (2, "i", pos or None)])))

    # overhead = size with 1 byte of content and all fields, like frag_msg_overhead in UsfTransportMgr::Init
    width = limit - ((len(piece(1, b"\0")) - 1) // 4 * 4 + 4)
    return [piece(o, message[o:o + width]) for o in range(0, len(message), width)]


def with_vector(data):
    b = Builder()
    v = b.bytes(data)
    return b.finish(b.table([(0, "o", v)]))


def with_string(s):
    return with_vector(s.encode() + b"\0")


def with_u32(n):
    b = Builder()
    return b.finish(b.table([(0, "I", n)]))


def reg_set_msg(path, values):
    b = Builder()
    p = b.string(path)
    pairs = []
    for name, value in values.items():
        n, w = b.string(name), b.string(str(value))
        pairs.append(b.table([(0, "o", n), (1, "o", w)]))
    v = b.offsets(pairs) if pairs else None
    return b.finish(b.table([(0, "o", p), (1, "o", v)]))


def reg_script_msg(text, cdt=0, mlb=0):
    b = Builder()
    v = b.string(text)
    return b.finish(b.table([(0, "o", v), (1, "I", cdt or None), (2, "I", mlb or None)]))


def start_msg(mode, period_ns, latency_ns=0, non_wakeup=True, client=1, stage=3, src=False, passive=False,
              android_time=False):
    """StartSamplingReq. mode: 1 continuous, 2 on change, 3 one shot (the AoC rejects 0). src = rate conversion in the
    AoC, stage = processing: -1 raw, 0 factory calibration, 1 environment, 2 runtime calibration, 3 everything."""
    b = Builder()
    return b.finish(b.table([
        (0, "i", mode), (1, "q", period_ns), (2, "q", latency_ns or None), (3, "B", src or None),
        (4, "B", passive or None), (5, "B", non_wakeup or None), (9, "i", None if stage == 3 else stage),
        (10, "q", client), (11, "B", android_time or None)]))


# --- reading responses ----------------------------------------------------------------------------------------------
def sensor_info(handle, t):
    """SensorInfoResp; field meanings from UsfSensor::ProcessSensorInfoReq and SensorHal::GetUsfSensorInfo."""
    return {"handle": handle, "name": t.string(0), "type": t.scalar(1, "i"), "range": t.scalar(2, "f"),
            "min_period_ns": t.scalar(3, "q"), "fifo": t.scalar(4, "i"), "max_period_ns": t.scalar(6, "q"),
            "vendor": t.string(7), "src": bool(t.scalar(8, "B")), "resolution": t.scalar(9, "f"), "path": t.string(10),
            "index": t.scalar(11, "i"), "hidden": bool(t.scalar(13, "B"))}


def parse_samples(raw):
    """Kind-9 message → (client, subscription, type, [(time ns, accuracy, (values…))]); only format 1 (compact)."""
    if len(raw) < 16:
        raise FlatBufferError("sample message too short")
    fmt, client, sub, head = struct.unpack_from("<4I", raw)
    if fmt != 1:
        raise FlatBufferError("sample format %d not supported" % fmt)
    width, count, kind = head >> 26, head >> 16 & 0x3FF, head & 0xFFFF
    if len(raw) < 16 + count * (8 + 4 * width):
        raise FlatBufferError("sample message cut off")
    out = []
    for i in range(count):
        o = 16 + i * (8 + 4 * width)
        z = struct.unpack_from("<Q", raw, o)[0]
        out.append((z & (1 << 60) - 1, z >> 60, struct.unpack_from("<%df" % width, raw, o + 8)))
    return client, sub, kind, out


class Reassembler:
    """Put the fragments of one channel back together (UsfMsgReassembler)."""

    def __init__(self):
        self.expected, self.parts = 0, b""

    def add(self, t):
        pos, data = t.scalar(2, "i"), t.bytes(3) or b""
        if pos == 0:
            self.expected, self.parts = t.scalar(1, "i"), b""
        if pos != len(self.parts) or pos + len(data) > self.expected:
            raise FlatBufferError("fragment does not fit (position %d, expected %d)" % (pos, len(self.parts)))
        self.parts += data
        return self.parts if len(self.parts) == self.expected else None


# --- connection -----------------------------------------------------------------------------------------------------
class AocChannel:
    """Both character devices, like EfwTransportClient; one message per read()/write(). Both must be read, otherwise the
    channel driver blocks the channel (AOCC_CMD_BLOCK_CHANNEL).

    aoc_channel_dev counts its 4-byte channel number in both return values: write() reports 4 bytes too many, read()
    appends 4 meaningless bytes. Neither matters (FlatBuffers are only read through their offsets, and libusf likewise
    only checks for "less than sent")."""

    def __init__(self):
        self.fd = []
        try:
            for g in (DEVICE, DEVICE_NW):
                self.fd.append(os.open(g, os.O_RDWR | os.O_NONBLOCK))
        except OSError as e:
            self.close()
            raise UsfError("cannot open %s (%s)" % (g, e.strerror)) from e

    def send(self, n, non_wakeup=False):
        deadline = time.monotonic() + 2
        while True:
            try:
                if os.write(self.fd[non_wakeup], n) < len(n):
                    raise UsfError("message only partly written")
                return
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise UsfError("the AoC has not accepted a message for 2 s") from None
                time.sleep(0.002)

    def read(self, timeout):
        """List of (channel number, message), empty on timeout."""
        ready = select.select(self.fd, [], [], max(0, timeout))[0]
        out = []
        for fd in ready:
            try:
                d = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError as e:
                raise UsfError("lost the connection to the AoC (%s)" % e.strerror) from e
            if d:
                out.append((self.fd.index(fd), d))
        return out

    def close(self):
        for fd in self.fd:
            os.close(fd)
        self.fd = []


class Client:
    def __init__(self, channel):
        self.ch = channel
        self.nr = 0
        self.parts = {}
        self.responses = {}
        self.samples = []           # sample messages not yet collected
        self.events = []
        self.handles = {}

    def _parse(self, channel, n):
        t = Table(n)
        kind, content = t.scalar(0, "i"), t.bytes(1) or b""
        if kind == RESPONSE:
            a = Table(content)
            self.responses[a.scalar(1, "i")] = (a.scalar(0, "i"), a.scalar(2, "i"), a.bytes(3))
        elif kind == SAMPLES:
            self.samples.append(parse_samples(content))
        elif kind == EVENT:
            e = Table(content)
            self.events.append((e.scalar(0, "i"), e.bytes(1)))
        elif kind == FRAGMENT:
            whole = self.parts.setdefault(channel, Reassembler()).add(Table(content))
            if whole is not None:
                self._parse(channel, whole)
        elif kind == BATCH:
            for e in Table(content).tables(0):
                if e.bytes(0):
                    self._parse(channel, e.bytes(0))

    def receive(self, timeout):
        """Process incoming messages; False if nothing arrived before the timeout."""
        batch = self.ch.read(timeout)
        for channel, n in batch:
            try:
                self._parse(channel, n)
            except FlatBufferError as e:
                print("usf: dropped an unreadable message: %s (%s…)" % (e, n[:24].hex()), file=sys.stderr)
        return bool(batch)

    def call(self, kind, handle, payload=None, non_wakeup=False, timeout=5.0, what=None):
        self.nr += 1
        nr = self.nr
        for part in fragment(request(kind, nr, handle, payload)):
            self.ch.send(part, non_wakeup)
        deadline = time.monotonic() + timeout
        while nr not in self.responses:
            rest = deadline - time.monotonic()
            if rest <= 0:
                raise UsfError("%s: no response after %g s" % (what or "request 0x%x" % kind, timeout))
            self.receive(rest)
        _, error, data = self.responses.pop(nr)
        if error:
            raise UsfError(what or "request 0x%x" % kind, error)
        return Table(data) if data else None

    def server(self, uuid):
        if uuid not in self.handles:
            t = self.call(GET_SERVER, SERVER_MANAGER, with_vector(uuid), what="server %s" % uuid.hex()[:8])
            self.handles[uuid] = t.scalar(0, "I")
        return self.handles[uuid]

    # --- registry
    def reg_read(self, path):
        t = self.call(REG_READ, self.server(UUID_REGISTRY), with_string(path), what="read registry %s" % path)
        return ({p.string(0): p.string(1) for p in t.tables(0)}, [k.string(0) for k in t.tables(1)]) if t else ({}, [])

    def reg_set(self, path, **values):
        self.call(REG_SET, self.server(UUID_REGISTRY), reg_set_msg(path, values), what="set registry %s" % path)

    def reg_script(self, text, cdt, mlb):
        self.call(REG_SCRIPT, self.server(UUID_REGISTRY), reg_script_msg(text, cdt, mlb), what="load registry script")

    def is_loaded(self):
        return self.reg_read("/")[0].get("loaded", "0") not in ("0", "")

    # --- sensors
    def sensors(self):
        t = self.call(SENSOR_LIST, self.server(UUID_SENSORS), what="sensor list")
        return [sensor_info(h, self.call(SENSOR_INFO, h, what="sensor %d" % h)) for h in (t.u32s(0) if t else [])]

    def start(self, handle, mode, period_ns, non_wakeup=True, **more):
        t = self.call(START, handle, start_msg(mode, period_ns, non_wakeup=non_wakeup, **more), non_wakeup,
                      what="start sensor %d" % handle)
        return t.scalar(0, "I") if t else 0

    def stop(self, handle, sub, non_wakeup=True):
        self.call(STOP, handle, with_u32(sub), non_wakeup, what="stop sensor %d" % handle)


# --- registry scripts -----------------------------------------------------------------------------------------------
TREE = "/sys/firmware/devicetree/base/chosen"


def device_id(tree=TREE):
    """(CDT, MLB) like UsfRegistryStoreFile::GetDevCdtInfo/GetDevMlbInfo; missing files count as 0."""
    def cdt(name):
        try:
            with open("%s/plat/%s" % (tree, name), "rb") as f:
                return int.from_bytes(f.read(4), "big")
        except OSError:
            return 0
    w = [cdt(n) for n in ("product", "stage", "major", "minor", "variant")]
    mlb = 0
    try:
        with open("%s/config/pcbcfg" % tree, "rb") as f:
            m = re.match(rb"MLB-?(0x[0-9a-fA-F]+|\d+)", f.read())
            mlb = int(m[1], 0) if m else 0
    except OSError:
        pass
    return w[0] << 16 | w[1] << 12 | w[2] << 8 | w[3] << 4 | w[4], mlb


def matches(text, cdt, mlb):
    """Evaluate filter lines (?+ ?- &+ &-) like UsfRegistryScriptParser: does the script belong to this device?"""
    pending = hit = False           # pending: the last ?+ line did not match, the next ?+ line still may
    for z in text.splitlines():
        z = z.split("#")[0].strip()
        if not z:
            continue
        if z[0] not in "?&":
            return not pending
        include, values = z[1] == "+", z[2:]
        if pending and z[:2] != "?+":
            return False
        if z[0] == "&":
            if (mlb in [int(w, 0) for w in values.split()]) != include:
                return False
            continue
        if include and hit:
            continue
        if ":" in values:
            value, mask = (int(w, 0) for w in values.split(":"))
            found = (cdt ^ value) & mask == 0
        else:
            found = cdt in [int(w, 0) for w in values.split()]
        if include:
            hit, pending = found, not found
        elif found:
            return False
    return not pending


def without_touch(text):
    """Remove /dev/ftm5 and /tbn, turn touch gestures off. Returns (new script, list of changes)."""
    out, changes, node, skip = [], [], None, False
    for z in text.splitlines():
        raw = z.split("#")[0].strip()
        if raw.startswith("+"):
            node = raw[1:]
            skip = any(node == p or node.startswith(p + "/") for p in ("/dev/ftm5", "/tbn"))
            if skip:
                changes.append("without " + node)
        if skip:
            continue
        m = re.match(r"(single_tap_enable|double_tap_enable|long_press_enable)=(?!0$)", raw)
        if node == "/vsc" and m:
            z = m[1] + "=0"
            changes.append("/vsc " + z)
        out.append(z)
    return "\n".join(out) + "\n", changes


def scripts(paths):
    for p in paths:
        if os.path.isdir(p):
            yield from scripts(sorted(q for q in (os.path.join(p, n) for n in os.listdir(p)) if os.path.isfile(q)))
        else:
            with open(p, encoding="utf-8", errors="replace") as f:
                yield p, f.read()


# --- commands -------------------------------------------------------------------------------------------------------
def prepare(a):
    cdt, mlb = device_id() if a.cdt is None else (a.cdt, a.mlb)
    print("Device ID: CDT 0x%x, MLB %d" % (cdt, mlb))
    out = []
    for name, text in scripts(a.file):
        if not matches(text, cdt, mlb):
            print("  - %s: for another device" % name)
            continue
        changes = []
        if not a.with_touch:
            text, changes = without_touch(text)
        print("  + %s: %d bytes%s" % (name, len(text.encode()), " (%s)" % "; ".join(changes) if changes else ""))
        out.append((name, text))
    return cdt, mlb, out


def cmd_load(k, a):
    if k.is_loaded() and not a.force:
        raise UsfError("The registry already counts as loaded (/ loaded is set). Android does not load it again then. "
                       "Stop oriole-sensors before the AoC starts, or use --force.")
    cdt, mlb, todo = prepare(a)
    if not todo:
        raise UsfError("No script matches this device, nothing loaded.")
    for name, text in todo:
        k.reg_script(text, cdt, mlb)
        print("loaded: " + name)
    if a.finish:
        k.reg_set("/", loaded=1)
        print("/ loaded=1 set, the AoC now creates the sensors")


def cmd_reg(k, a, path=None, depth=0):
    path = path or a.path
    values, children = k.reg_read(path)
    print("  " * depth + path)
    for n, w in values.items():
        print("  " * depth + "  %s=%s" % (n, w))
    for child in children:
        cmd_reg(k, a, path.rstrip("/") + "/" + child, depth + 1)


def cmd_status(k, a):
    print("Registry loaded: " + ("yes" if k.is_loaded() else "no"))
    s = k.sensors()
    print("Sensors: %d, %d of them hidden" % (len(s), sum(x["hidden"] for x in s)))


def cmd_sensors(k, a):
    print("%6s  %-28s %-34s %-12s %10s %10s  %s" % ("Handle", "Type", "Name", "Vendor", "max. Hz", "Range", "Path"))
    for s in sorted(k.sensors(), key=lambda s: (s["type"], s["index"])):
        hz = "%.1f" % (1e9 / s["min_period_ns"]) if s["min_period_ns"] > 0 else "-"
        print("%6d  %-28s %-34s %-12s %10s %10g  %s%s" % (
            s["handle"], "%s (%d.%d)" % (TYPES.get(s["type"], "?"), s["type"], s["index"]), s["name"], s["vendor"], hz,
            s["range"], s["path"] or "", " [hidden]" if s["hidden"] else ""))


def reporting_mode(kind):
    return ONE_SHOT if kind in ONE_SHOT_TYPES else ON_CHANGE if kind in ON_CHANGE_TYPES else CONTINUOUS


def cmd_sample(k, a):
    found = [s for s in k.sensors() if str(s["handle"]) == a.sensor or TYPES.get(s["type"], "") == a.sensor]
    if not found:
        raise UsfError("there is no sensor \"%s\" (see: oriole-usf sensors)" % a.sensor)
    s = found[0]
    mode = reporting_mode(s["type"])
    period = max(int(1e9 / a.rate), s["min_period_ns"])
    print("%s (handle %d), mode %d, %g Hz, %g s" % (s["name"], s["handle"], mode, 1e9 / period, a.duration))
    sub = k.start(s["handle"], mode, period, non_wakeup=not a.wakeup, src=mode == CONTINUOUS and s["src"])
    n = 0
    try:
        deadline = time.monotonic() + a.duration
        while time.monotonic() < deadline:
            k.receive(deadline - time.monotonic())
            while k.samples:
                _, origin, _, batch = k.samples.pop(0)
                for t, accuracy, values in batch if origin == sub else []:
                    n += 1
                    print("%14.6f s  accuracy %d  %s" % (t / 1e9, accuracy, "  ".join("%12.5f" % w for w in values)))
    except KeyboardInterrupt:
        pass
    finally:
        k.stop(s["handle"], sub, non_wakeup=not a.wakeup)
    print("%d samples" % n)


def number(s):
    return int(s, 0)


def main(argv=None, channel=None):
    p = argparse.ArgumentParser(prog="oriole-usf", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    u = p.add_subparsers(dest="command", required=True)
    for name in ("status", "finish", "sensors"):
        u.add_parser(name)
    u.add_parser("reg").add_argument("path", nargs="?", default="/")
    for name in ("load", "check"):
        q = u.add_parser(name)
        q.add_argument("file", nargs="+")
        q.add_argument("--cdt", type=number, help="device ID instead of the one from the device tree, e.g. 0x34100")
        q.add_argument("--mlb", type=number, default=0)
        q.add_argument("--with-touch", action="store_true", help="load the script unchanged (see above)")
        if name == "load":
            q.add_argument("--finish", action="store_true", help="set / loaded=1 afterwards")
            q.add_argument("--force", action="store_true", help="also when the registry is already loaded")
    q = u.add_parser("sample")
    q.add_argument("sensor")
    q.add_argument("--rate", type=float, default=5)
    q.add_argument("--duration", type=float, default=3)
    q.add_argument("--wakeup", action="store_true", help="wake-up variant (keeps the phone awake 200 ms per message)")
    a = p.parse_args(argv)
    if a.command == "sample" and not a.rate > 0:
        p.error("--rate must be greater than 0")
    try:
        if a.command == "check":
            prepare(a)
            return 0
        channel = channel or AocChannel()
        try:
            k = Client(channel)
            if a.command == "finish":
                k.reg_set("/", loaded=1)
            else:
                {"status": cmd_status, "reg": cmd_reg, "load": cmd_load, "sensors": cmd_sensors,
                 "sample": cmd_sample}[a.command](k, a)
        finally:
            channel.close()
    except (UsfError, FlatBufferError, OSError) as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
