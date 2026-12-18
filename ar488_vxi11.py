#!/usr/bin/env python3
"""AR488 -> VXI-11 gateway.

Holds one or more AR488 USB-GPIB adapters open and exposes every GPIB address
on them as a VXI-11 network instrument, so any VISA library can reach them as

    TCPIP::<pi-address>::gpib0,16::INSTR
    TCPIP::<pi-address>::gpib1,5::INSTR

The serial ports stay open for the life of the service, which matters because
opening the port resets the Arduino inside the adapter.
"""

import argparse
import logging
import os
import re
import signal
import termios
import sys
import threading
import time
import collections
import contextlib
import ipaddress
from concurrent.futures import ThreadPoolExecutor
import tomllib

import serial

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vxi11_server as Vxi11  # noqa: E402  (vendored, patched)
from vxi11_server import vxi11 as V  # noqa: E402
from vxi11_server import instrument_server as IS  # noqa: E402

log = logging.getLogger("ar488-vxi11")

VERSION = "1.0"
EOT = 0x04                     # byte AR488 appends when it sees EOI (++eot_char)
ESCAPE_BYTES = {0x0A, 0x0D, 0x1B, 0x2B}   # LF CR ESC '+' must be escaped in data
WRITE_CHUNK = 48               # raw bytes per serial line (escaped worst case 96 + LF)
LINE_MAX = 110                 # escaped bytes per line with gpibpi firmware (line buffer 128; 2 lines fit its 256-byte input buffer)
DLE = 0x10                     # gpibpi firmware with ++eot_escape 1: DLE x = data byte x
BAUDS = (500000, 115200)       # tried in this order when no baud is configured
SYNC_TIMEOUT_S = 10            # max time for the adapter to push one chunk onto the bus
AR488_MAX_TMO_MS = 3000        # firmware limit for ++read_tmo_ms
EOT_SETTLE_S = 0.02            # quiet time after EOT before we trust it is the end
RETRY_MARGIN_S = 0.15          # slack after the firmware read timeout before acting
NO_EOI_TMO_MS = 200            # firmware read timeout for instruments that never send EOI


class AdapterError(Exception):
    pass


# termios.error (e.g. EIO on an unplugged port) is not an OSError subclass
SERIAL_ERRORS = (serial.SerialException, OSError, termios.error)


# ---- finding adapters by the name stored in them (++id name) ---------------
# Opening a serial port resets the Arduino in an AR488, so never probe a port
# that an adapter is using: PORTS_IN_USE holds their real device paths.
SERIAL_DIR = "/dev/serial/by-path"
PORT_LOCK = threading.Lock()
PORTS_IN_USE = set()
DISCOVERY_LOCK = threading.Lock()
_discovered = {}            # stored name -> port path, from the last probe
_discovered_at = 0.0
DISCOVERY_MAX_AGE_S = 15


def _line_query(ser, line, timeout=1.0):
    ser.reset_input_buffer()
    ser.write(line.encode("ascii") + b"\n")
    deadline = time.monotonic() + timeout
    buf = b""
    while time.monotonic() < deadline:
        buf += ser.read(ser.in_waiting or 1)
        if buf.endswith(b"\n"):
            break
    return buf.decode("ascii", "replace").strip()


def open_ar488(path, bauds=BAUDS, reset_delay=2.5, timeout=0.2):
    """Open path and find the baud rate its AR488 answers at.
    Returns (serial, version), or (None, None) if nothing answers like an AR488.
    Only the first open resets the Arduino; changing the baud rate afterwards doesn't."""
    ser = serial.Serial(path, bauds[0], timeout=timeout, write_timeout=5)
    try:
        time.sleep(reset_delay)               # Arduino resets on open (DTR)
        for b in bauds:
            if ser.baudrate != b:
                ser.baudrate = b
            # Bytes from a wrong-baud attempt can leave the adapter's line buffer
            # mid-line (or after an escape character), so the first command after a
            # switch may be lost: end the line with empty lines and ask twice.
            for attempt in range(2):
                ser.write(b"\n\n")
                time.sleep(0.1)
                ser.reset_input_buffer()
                ver = _line_query(ser, "++ver", 0.7)
                if "AR488" in ver:
                    time.sleep(0.05)
                    ser.reset_input_buffer()
                    return ser, ver.splitlines()[-1].strip()
        ser.close()
        return None, None
    except BaseException:
        ser.close()
        raise


def probe_port(path, reset_delay=2.5):
    """(version, stored name, baud) of the AR488 on path, or None if it isn't one."""
    try:
        ser, ver = open_ar488(path, BAUDS, reset_delay)
        if ser is None:
            return None
        with ser:
            return ver, _line_query(ser, "++id name"), ser.baudrate
    except SERIAL_ERRORS:
        return None


def free_ports():
    if not os.path.isdir(SERIAL_DIR):
        return []
    with PORT_LOCK:
        busy = set(PORTS_IN_USE)
    # ports configured for RS-232 instruments: never send them AR488 probes
    busy |= RESERVED_PORTS | {os.path.realpath(s.port) for s in list(SERIALS.values())}
    ports = (os.path.join(SERIAL_DIR, p) for p in sorted(os.listdir(SERIAL_DIR)))
    return [p for p in ports if os.path.realpath(p) not in busy]


def discover(force=False):
    """Probe all free USB serial ports in parallel. Returns {path: (version, name)}
    and refreshes the name -> path cache used by locate()."""
    global _discovered, _discovered_at
    ports = free_ports()
    results = {}

    def worker(p):
        r = probe_port(p)
        if r:
            results[p] = r
    threads = [threading.Thread(target=worker, args=(p,)) for p in ports]
    [t.start() for t in threads]
    [t.join() for t in threads]
    _discovered = {name.lower(): (p, baud) for p, (_, name, baud) in results.items() if name}
    _discovered_at = time.monotonic()
    for p, (ver, name, baud) in sorted(results.items()):
        log.info("found AR488 %r on %s at %d baud (%s)", name or "<no name>", p, baud, ver)
    return results


def locate(name):
    """(port, baud) of the adapter whose stored name is `name`."""
    with DISCOVERY_LOCK:
        fresh = time.monotonic() - _discovered_at < DISCOVERY_MAX_AGE_S
        hit = _discovered.get(name) if fresh else None
        if hit and hit[0] in free_ports():
            return hit
        discover()
        hit = _discovered.get(name)
        if not hit:
            raise AdapterError(f"{name}: no adapter with stored name {name!r} found")
        return hit


def port_gone(ser):
    """True if the open port's device no longer exists: the adapter was unplugged,
    and what is plugged in now (even the same adapter) is a new device."""
    try:
        return ser is not None and os.fstat(ser.fileno()).st_nlink == 0
    except (OSError, ValueError, serial.SerialException):
        return True


class ReadTimeout(Exception):
    pass


class WriteTimeout(Exception):
    """The instrument didn't accept a byte in time; the firmware drops the rest."""


class AR488Adapter:
    """One AR488 adapter = one GPIB bus. All access is serialised by self.lock."""

    def __init__(self, name, port, baud=None, reset_delay=2.5, ifc_on_open=True,
                 no_eoi=(), auto_no_eoi=True, no_eoi_tmo_ms=NO_EOI_TMO_MS):
        self.name = name
        self.port = port
        self.baud = baud
        self.reset_delay = reset_delay
        self.ifc_on_open = ifc_on_open
        # Addresses whose instrument does not assert EOI at the end of a reply
        # (e.g. HP 3245A with END OFF). The AR488 can only notice the end of
        # such a reply by its inter-character timeout, so use a short one.
        self.no_eoi = set(no_eoi)
        self.auto_no_eoi = auto_no_eoi
        self.no_eoi_tmo_ms = no_eoi_tmo_ms
        self.eoi_seen = set()
        self.lock = threading.Lock()
        self.ser = None
        self.version = None
        self.current_port = None  # port actually in use (self.port may be None)
        self._real = None
        self._addr = None
        self._eoi = None
        self._tmo = None
        self.eot_esc = False      # firmware escapes EOT/DLE in replies (gpibpi build)
        self.opens = 0            # successful opens (more than 1 = reconnected)
        self.serial_errors = 0
        self.last_error = ""
        self.opened_at = 0.0
        self._busy_until = 0.0    # a ++read abandoned on client timeout may still run until then
        self.rxbuf = 64           # firmware serial receive buffer

    # ---- low level -------------------------------------------------------
    def open(self):
        """Open the adapter. With no fixed port, find it by the name stored in
        it (++id name). Either way, refuse an adapter that reports another name."""
        self.close()
        port, found_baud = (self.port, None) if self.port else locate(self.name)
        bauds = (self.baud,) if self.baud else \
            ((found_baud,) + tuple(b for b in BAUDS if b != found_baud) if found_baud else BAUDS)
        real = os.path.realpath(port)
        with PORT_LOCK:
            if real in PORTS_IN_USE:
                raise AdapterError(f"{self.name}: {port} is already used by another bus")
            PORTS_IN_USE.add(real)
        self._real = real
        try:
            log.info("%s: opening %s", self.name, port)
            ser, ver = open_ar488(port, bauds, self.reset_delay, timeout=0.5)
            if ser is None:
                raise AdapterError(f"{self.name}: no AR488 answers on {port} "
                                   f"at {', '.join(map(str, bauds))} baud")
            self.ser = ser
            self._addr = self._eoi = self._tmo = None
            self.version = ver
            stored = self._query("++id name")
            if stored and stored.lower() != self.name:
                raise AdapterError(f"{self.name}: the adapter on {port} is named {stored!r}, "
                                   f"not {self.name!r} (moved to another USB socket?)")
            if not stored:
                log.warning("%s: adapter on %s has no stored name; to pin it, send "
                            "'++id name %s' and '++savecfg' to it", self.name, port, self.name)
            self.current_port = port
        except BaseException:
            self.close()
            raise
        # controller mode, no auto-read, assert EOI on last byte, send data
        # verbatim (client supplies its own terminator), mark EOI with EOT byte.
        # One command at a time, each confirmed: the AR488 has no flow control
        # and a 64-byte input buffer, so a burst can be partly dropped.
        try:
            # gpibpi firmware extras: escaped EOT in replies and a bigger input buffer.
            # Other firmware doesn't know these commands and answers with an error or nothing.
            esc = self._query("++eot_escape", 0.5) in ("0", "1")
            rx = self._query("++rxbuf", 0.5) if esc else ""
            self.rxbuf = int(rx) if rx.isdigit() and int(rx) >= 64 else 64
            setup = ["++mode 1", "++auto 0", "++eos 3", "++eot_enable 1", f"++eot_char {EOT}", "++eoi 1"]
            want = ["1", "0", "3", "1", str(EOT), "1"]
            checks = ["++mode", "++auto", "++eos", "++eot_enable", "++eot_char", "++eoi"]
            if esc:
                setup.append("++eot_escape 1")
                want.append("1")
                checks.append("++eot_escape")
            if self.ifc_on_open:
                setup.append("++ifc")
            for c in setup:
                self._cmd(c)
                if not self._query("++addr", 2.0).isdigit():
                    raise AdapterError(f"{self.name}: no answer during setup ({c})")
            got = [self._query(q) for q in checks]
            if got != want:
                raise AdapterError(f"{self.name}: setup not applied, adapter reports {got}")
            self.eot_esc = esc
            self._eoi = True
        except BaseException:
            self.close()
            raise
        self.opens += 1
        self.opened_at = time.time()
        log.info("%s: ready, %s, %d baud%s", self.name, self.version, self.ser.baudrate,
                 f", escaped EOT, {self.rxbuf}-byte input buffer" if self.eot_esc else "")

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self.current_port = None
        if self._real:
            with PORT_LOCK:
                PORTS_IN_USE.discard(self._real)
            self._real = None

    def _ensure_open(self):
        if port_gone(self.ser):
            log.warning("%s: adapter was unplugged, reconnecting", self.name)
            self.close()
        if self.ser is None:
            try:
                self.open()
            except SERIAL_ERRORS as e:
                raise AdapterError(f"{self.name}: cannot open {self.port or 'adapter'}: {e}")

    def _cmd(self, line):
        self.ser.write(line.encode("ascii") + b"\n")

    def _query(self, line, timeout=1.0):
        return _line_query(self.ser, line, timeout)

    def _set_addr(self, addr):
        if self._addr != addr:
            self._cmd(f"++addr {addr}")
            self._addr = addr

    def _set_eoi(self, on):
        if self._eoi != on:
            self._cmd(f"++eoi {1 if on else 0}")
            self._eoi = on

    def _set_tmo(self, ms):
        ms = max(1, min(AR488_MAX_TMO_MS, int(ms)))
        if self._tmo != ms:
            self._cmd(f"++read_tmo_ms {ms}")
            self._tmo = ms

    def _run(self, fn, *args):
        """Run fn under the bus lock; on serial failure drop the port so the
        next call reopens it (handles unplug / replug)."""
        with self.lock:
            self._ensure_open()
            try:
                if time.monotonic() < self._busy_until:
                    # The firmware can't be interrupted inside ++read: anything sent
                    # now would only be handled after its timeout. Wait for that.
                    self._sync()
                    self.ser.reset_input_buffer()
                self._busy_until = 0.0
                return fn(*args)
            except SERIAL_ERRORS as e:
                log.error("%s: serial error: %s", self.name, e)
                self.serial_errors += 1
                self.last_error = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}"
                self.close()
                raise AdapterError(str(e))

    # ---- operations ------------------------------------------------------
    def write(self, addr, data, end=True, timeout_s=None):
        return self._run(self._write, addr, data, end, timeout_s)

    @staticmethod
    def _escaped_lines(data, line_max):
        """Split data into ESC-escaped lines of at most line_max bytes (plus LF)."""
        lines, cur = [], bytearray()
        for b in data:
            n = 2 if b in ESCAPE_BYTES else 1
            if len(cur) + n > line_max:
                lines.append(cur)
                cur = bytearray()
            if n == 2:
                cur.append(0x1B)
            cur.append(b)
        lines.append(cur)
        return [bytes(l) for l in lines]

    def _write(self, addr, data, end, timeout_s=None):
        self.ser.reset_input_buffer()
        self._set_addr(addr)
        # The firmware waits read_tmo_ms for the instrument to accept each byte and
        # then silently drops the rest of the line. That is whatever the last read
        # left (200 ms for no-EOI instruments), too short for an instrument that holds
        # the bus while it settles (HP 3245A), so give writes the client's timeout.
        if timeout_s:
            self._set_tmo(timeout_s * 1000)
        line_budget = self._tmo / 1000 if self._tmo else None
        # The AR488 has no flow control: while it is clocking one line out on
        # GPIB, what follows waits in its serial input buffer (64 bytes on stock
        # firmware) and anything beyond that is dropped. So never have more
        # unconfirmed bytes outstanding than fit; _sync() confirms.
        if self.rxbuf > 64:
            lines = self._escaped_lines(data, LINE_MAX)
            budget = self.rxbuf - 16           # room for ++eoi / ++addr lines
        else:
            lines = [l for i in range(0, max(len(data), 1), WRITE_CHUNK)
                     for l in self._escaped_lines(data[i:i + WRITE_CHUNK], 2 * WRITE_CHUNK)]
            budget = 0                         # one line, then sync
        outstanding = 0
        sent_at = time.monotonic()
        for i, line in enumerate(lines):
            last = i == len(lines) - 1
            if self._eoi != (end and last):
                cmd = f"++eoi {1 if end and last else 0}\n".encode()
            else:
                cmd = b""
            if outstanding and outstanding + len(cmd) + len(line) + 1 > budget:
                self._write_sync(sent_at, line_budget)
                outstanding = 0
            if not outstanding:
                sent_at = time.monotonic()
            self.ser.write(cmd + line + b"\n")
            self._eoi = end and last if cmd else self._eoi
            outstanding += len(cmd) + len(line) + 1
            if budget == 0:
                self._write_sync(sent_at, line_budget)
                outstanding = 0
        if outstanding:
            self._write_sync(sent_at, line_budget)
        self._set_eoi(True)

    def _write_sync(self, sent_at, line_budget):
        """_sync() after writing; a write that took the whole handshake timeout
        means a byte wasn't accepted and the firmware dropped the rest."""
        self._sync()
        took = time.monotonic() - sent_at
        if line_budget and took >= line_budget:
            raise WriteTimeout(f"{self.name}: addr {self._addr} didn't accept the data within "
                               f"{line_budget:.1f} s (busy?); the command was not delivered")

    def _sync(self):
        """Barrier: the AR488 executes commands in order, so once it answers
        '++addr' every byte sent before it has been handled."""
        self._cmd("++addr")
        deadline = time.monotonic() + SYNC_TIMEOUT_S
        buf = b""
        while not buf.endswith(b"\n"):
            if time.monotonic() > deadline:
                raise AdapterError(f"{self.name}: adapter stopped responding (GPIB handshake stuck?)")
            buf += self.ser.read(self.ser.in_waiting or 1)
        if buf.strip() != str(self._addr).encode():
            # Some bytes were lost or garbled: the adapter's state is unknown.
            # Forget the cached settings so they are sent again, and fail this call.
            self._addr = self._eoi = self._tmo = None
            raise AdapterError(f"{self.name}: unexpected sync reply {buf!r}, data may not have arrived")

    def read(self, addr, timeout_s):
        return self._run(self._read, addr, timeout_s)

    def _read(self, addr, timeout_s):
        self.ser.reset_input_buffer()
        self._set_addr(addr)
        no_eoi = addr in self.no_eoi
        self._set_tmo(self.no_eoi_tmo_ms if no_eoi else timeout_s * 1000)
        wait = self._tmo / 1000 + RETRY_MARGIN_S
        deadline = time.monotonic() + timeout_s
        buf = bytearray()
        dle = False                   # escaped mode: previous byte was DLE
        while True:
            self._cmd("++read eoi")
            issued = time.monotonic()
            # AR488 gives up silently after read_tmo_ms with no data; if the
            # client allows longer than that, ask again.
            retry_at = time.monotonic() + wait
            while True:
                n = self.ser.in_waiting
                if n and self.eot_esc:
                    # gpibpi firmware: data EOT/DLE bytes arrive as DLE x, so an
                    # unescaped EOT is always the end of the reply
                    for b in self.ser.read(n):
                        if dle:
                            buf.append(b)
                            dle = False
                        elif b == DLE:
                            dle = True
                        elif b == EOT:
                            self.eoi_seen.add(addr)
                            return bytes(buf)
                        else:
                            buf.append(b)
                    retry_at = time.monotonic() + wait
                    continue
                if n:
                    buf += self.ser.read(n)
                    retry_at = time.monotonic() + wait
                    if buf and buf[-1] == EOT:
                        time.sleep(EOT_SETTLE_S)
                        if not self.ser.in_waiting:
                            self.eoi_seen.add(addr)
                            return bytes(buf[:-1])
                    continue
                now = time.monotonic()
                if now >= deadline or (now >= retry_at and buf):
                    if buf:   # firmware timed out after data without EOI
                        if not no_eoi:
                            if self.auto_no_eoi and addr not in self.eoi_seen:
                                self.no_eoi.add(addr)
                                log.info("%s: addr %d does not assert EOI; using %d ms "
                                         "end-of-reply timeout from now on",
                                         self.name, addr, self.no_eoi_tmo_ms)
                            else:
                                log.warning("%s: addr %d read ended without EOI", self.name, addr)
                        return bytes(buf)
                    self._busy_until = issued + self._tmo / 1000 + RETRY_MARGIN_S
                    raise ReadTimeout()
                if now >= retry_at:
                    break     # firmware timed out with nothing: re-issue ++read
                time.sleep(0.002)

    def spoll(self, addr):
        def f():
            self._set_addr(addr)
            r = self._query("++spoll", 2.0)
            try:
                return int(r)
            except ValueError:
                raise AdapterError(f"bad spoll reply {r!r}")
        return self._run(f)

    def srq_line(self):
        """True while some instrument on this bus asserts SRQ."""
        return self._run(lambda: self._query("++srq", 0.5)) == "1"

    def find_listeners(self):
        """Addresses that acknowledge as listeners on the bus (GPIB-level check,
        works for instruments that answer no queries). Needs AR488 >= 0.53."""
        def f():
            r = self._query("++fndl all", 5.0)
            if not r or r.startswith("Transmit failed"):
                return []          # nothing powered on the bus acknowledges at all
            if not re.fullmatch(r"[0-9:,]+", r):
                raise AdapterError(f"++fndl not supported by {self.version or 'firmware'} ({r!r})")
            return r.split(",")
        return self._run(f)

    def simple(self, addr, cmd):
        def f():
            self._set_addr(addr)
            self._cmd(cmd)
            self.ser.flush()
        return self._run(f)

    def trigger_group(self, addrs):
        """Send GET to several addresses in one adapter command (a GET each, back to
        back: well under a millisecond apart)."""
        def f():
            self._cmd("++trg " + " ".join(str(int(a)) for a in addrs))
            self._sync()
        return self._run(f)

    def local_all(self):
        """Return every instrument on the bus to local (REN pulsed off). They go back
        to remote when next addressed."""
        def f():
            self._cmd("++loc all")
            self._sync()
        return self._run(f)


class NotSupported(Exception):
    pass


# ---- RS-232 instruments -------------------------------------------------------
SERIAL_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PARITIES = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD,
            "M": serial.PARITY_MARK, "S": serial.PARITY_SPACE}
TERMS = {"lf": b"\n", "cr": b"\r", "crlf": b"\r\n", "lfcr": b"\n\r", "none": b""}
SERIAL_KEYS = {"port": str, "baud": int, "data_bits": int, "parity": str, "stop_bits": float,
               "flow": str, "write_termination": str, "read_termination": str,
               "stb_query": str, "trigger_cmd": str, "local_cmd": str, "remote_cmd": str,
               "clear_cmd": str, "description": str, "mode": str, "stale_s": float}
LISTEN_LINE_RE = re.compile(r"^\s*([A-Za-z_][\w.\-]*)\s*[=:]\s*(\S.*?)\s*$")
LISTEN_NUM_RE = re.compile(r"^\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*$")
LISTEN_ALL = ("READ?", "FETCH?", "FETC?", "MEAS?", "DATA?")
SCPI_NAN = "9.91E37"


def serial_config_errors(cfg):
    """List of problems with a [[serial]] entry (empty if it's fine)."""
    errs = []
    if not SERIAL_NAME_RE.match(str(cfg.get("name", ""))) or NAME_RE.match(str(cfg.get("name", ""))) \
            or str(cfg.get("name", "")).startswith("gpib") or cfg.get("name") == "inst0":
        errs.append("name: letters, digits, - and _, starting with a letter (not gpib…, inst0)")
    if not str(cfg.get("port", "")).startswith("/dev/"):
        errs.append("port must be a /dev/... path (best: /dev/serial/by-id/...)")
    for k in cfg:
        if k not in SERIAL_KEYS and k != "name":
            errs.append(f"unknown setting {k}")
    if int(cfg.get("baud", 9600)) not in serial.Serial.BAUDRATES:
        errs.append("baud: not a standard rate")
    if int(cfg.get("data_bits", 8)) not in (5, 6, 7, 8):
        errs.append("data_bits: 5 to 8")
    if str(cfg.get("parity", "N")).upper()[:1] not in PARITIES:
        errs.append("parity: N, E, O, M or S")
    if float(cfg.get("stop_bits", 1)) not in (1, 1.5, 2):
        errs.append("stop_bits: 1, 1.5 or 2")
    if str(cfg.get("flow", "none")) not in ("none", "xonxoff", "rtscts", "dsrdtr"):
        errs.append("flow: none, xonxoff, rtscts or dsrdtr")
    if str(cfg.get("write_termination", "lf")) not in TERMS or cfg.get("write_termination") == "none":
        errs.append("write_termination: lf, cr, crlf or lfcr")
    if str(cfg.get("read_termination", "auto")) not in ("auto", "lf", "cr", "crlf", "lfcr"):
        errs.append("read_termination: auto, lf, cr, crlf or lfcr")
    if str(cfg.get("mode", "query")) not in ("query", "listen"):
        errs.append("mode: query or listen")
    try:
        if float(cfg.get("stale_s", 30)) < 0:
            errs.append("stale_s: 0 or more")
    except (TypeError, ValueError):
        errs.append("stale_s: a number of seconds")
    return errs


class SerialInstrument:
    """One RS-232 instrument on a USB serial cable. Like an AR488 bus, the port
    stays open and all access goes through self.lock.

    Messages are lines: a write gets the instrument's terminator appended (any
    CR/LF the client put at the end is replaced), and a read returns one line,
    ending in LF whatever the instrument uses, so clients see GPIB-style replies.

    mode = "listen" is for devices that send readings on their own (an Arduino
    printing "t1=+18.25" lines): a thread reads the port all the time and keeps
    the latest value of each key, and the gateway answers queries from those:
    READ? all values (keys in natural order), <key>? one value, KEYS?, AGE?,
    LINE? (last line) and *IDN?. A value older than stale_s reads as 9.91E37
    (SCPI not-a-number). Other commands are passed on to the device."""

    def __init__(self, name, port, baud=9600, data_bits=8, parity="N", stop_bits=1,
                 flow="none", write_termination="lf", read_termination="auto",
                 stb_query="", trigger_cmd="*TRG", local_cmd="", remote_cmd="",
                 clear_cmd="", description="", mode="query", stale_s=30):
        self.name = name
        self.values = {}            # listen mode: key -> (text, time received)
        self.last_line = ("", 0.0)
        self.lines = 0
        self.retired = False        # deleted: the listener thread ends
        self._listener = None
        self._reply = None
        self.lock = threading.Lock()
        self.ser = None
        self.current_port = None
        self._real = None
        self.opens = 0
        self.serial_errors = 0
        self.last_error = ""
        self.opened_at = 0.0
        self.configure(port=port, baud=baud, data_bits=data_bits, parity=parity,
                       stop_bits=stop_bits, flow=flow, write_termination=write_termination,
                       read_termination=read_termination, stb_query=stb_query,
                       trigger_cmd=trigger_cmd, local_cmd=local_cmd, remote_cmd=remote_cmd,
                       clear_cmd=clear_cmd, description=description, mode=mode,
                       stale_s=stale_s)

    def configure(self, **kw):
        for k, v in kw.items():
            setattr(self, k, SERIAL_KEYS[k](v) if k in SERIAL_KEYS and v is not None else v)
        self.parity = self.parity.upper()[:1]
        if self.stop_bits == int(self.stop_bits):
            self.stop_bits = int(self.stop_bits)

    def config(self):
        return {k: getattr(self, k) for k in SERIAL_KEYS}

    @property
    def settings_text(self):
        return f"{self.baud} {self.data_bits}{self.parity}{self.stop_bits}" + \
            ("" if self.flow == "none" else f" {self.flow}")

    def open(self):
        self.close()
        real = os.path.realpath(self.port)
        with PORT_LOCK:
            if real in PORTS_IN_USE:
                raise AdapterError(f"{self.name}: {self.port} is already in use")
            PORTS_IN_USE.add(real)
        self._real = real
        try:
            self.ser = serial.Serial(
                self.port, self.baud, bytesize=self.data_bits, parity=PARITIES[self.parity],
                stopbits=self.stop_bits, xonxoff=self.flow == "xonxoff",
                rtscts=self.flow == "rtscts", dsrdtr=self.flow == "dsrdtr",
                timeout=0.2 if self.mode == "listen" else 0.02, write_timeout=10)
        except BaseException:
            self.close()
            raise
        self._rx = bytearray()          # bytes received after the last line
        self._skip = None               # LF/CR to drop if it follows a CR/LF ("auto")
        self.current_port = self.port
        self.opens += 1
        self.opened_at = time.time()
        log.info("%s: opened %s, %s", self.name, self.port, self.settings_text)

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self.current_port = None
        if self._real:
            with PORT_LOCK:
                PORTS_IN_USE.discard(self._real)
            self._real = None

    def _run(self, fn, *args):
        with self.lock:
            try:
                if port_gone(self.ser):
                    log.warning("%s: port was unplugged, reconnecting", self.name)
                    self.close()
                if self.ser is None:
                    self.open()
                return fn(*args)
            except SERIAL_ERRORS as e:
                log.error("%s: serial error: %s", self.name, e)
                self.serial_errors += 1
                self.last_error = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}"
                self.close()
                raise AdapterError(f"{self.name}: {e}")

    def _send(self, data):
        # a new message: anything still unread belongs to an abandoned exchange
        self.ser.reset_input_buffer()
        self._rx.clear()
        self._skip = None
        self.ser.write(data)
        self.ser.flush()

    def write(self, data, end=True):
        if self.mode == "listen":
            return self._listen_write(data)

        def f():
            if end:
                self._send(data.rstrip(b"\r\n") + TERMS[self.write_termination])
            else:
                self.ser.write(data)
        self._run(f)

    def command(self, cmd):
        if self.mode == "listen":
            return self._listen_write(cmd.encode("latin-1"))
        self._run(lambda: self._send(cmd.encode("latin-1") + TERMS[self.write_termination]))

    def read(self, timeout_s):
        """One line, returned with a single LF at the end."""
        if self.mode == "listen":
            with self.lock:
                r, self._reply = self._reply, None
            if r is None:
                raise ReadTimeout()
            return r.encode("latin-1") + b"\n"
        return self._run(self._readline, timeout_s)

    def _readline(self, timeout_s):
        """Caller holds self.lock (via _run)."""
        deadline = time.monotonic() + timeout_s
        rt = self.read_termination
        while True:
            if self._skip is not None and self._rx[:1] == self._skip:
                del self._rx[:1]
            if self._rx:
                self._skip = None
            if rt == "auto":
                idx = [i for i in (self._rx.find(b"\r"), self._rx.find(b"\n")) if i >= 0]
                if idx:
                    i = min(idx)
                    line, ch = bytes(self._rx[:i]), self._rx[i:i + 1]
                    del self._rx[:i + 1]
                    self._skip = b"\n" if ch == b"\r" else b"\r"
                    return line + b"\n"
            else:
                t = TERMS[rt]
                i = self._rx.find(t)
                if i >= 0:
                    line = bytes(self._rx[:i])
                    del self._rx[:i + len(t)]
                    return line + b"\n"
            if time.monotonic() >= deadline:
                raise ReadTimeout()
            chunk = self.ser.read(self.ser.in_waiting or 1)
            if chunk:
                self._rx += chunk

    def stb(self):
        """Status byte by query (RS-232 has no serial poll), as one exchange."""
        if not self.stb_query or self.mode == "listen":
            raise NotSupported()

        def f():
            self._send(self.stb_query.encode("latin-1") + TERMS[self.write_termination])
            return self._readline(3.0)
        r = self._run(f).strip()
        try:
            return int(float(r))
        except ValueError:
            raise AdapterError(f"{self.name}: bad reply to {self.stb_query}: {r!r}")

    def simple(self, op):
        cmd = {"clear": self.clear_cmd, "trigger": self.trigger_cmd, "local": self.local_cmd}[op]
        if self.mode == "listen":
            if op == "clear":
                with self.lock:
                    self._reply = None
                return
            if not cmd:
                raise NotSupported()
            return self._listen_write(cmd.encode("latin-1"))
        if op == "clear":
            def f():
                self.ser.reset_output_buffer()
                self._send(cmd.encode("latin-1") + TERMS[self.write_termination] if cmd else b"")
            return self._run(f)
        if not cmd:
            raise NotSupported()
        self.command(cmd)


    # ---- listen mode
    @staticmethod
    def _natural(k):
        return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", k.lower())]

    def keys(self):
        return sorted(self.values, key=self._natural)

    def value_text(self, key, now=None):
        txt, t = self.values[key]
        now = time.time() if now is None else now
        return SCPI_NAN if self.stale_s and now - t > self.stale_s else txt

    def _answer(self, q):
        u = q.upper()
        now = time.time()
        keys = self.keys()
        if u == "*IDN?":
            return f"AR488-VXI11,{self.name} listener,0,{self.description or os.path.basename(self.port)}"
        if u in LISTEN_ALL:
            return ",".join(self.value_text(k, now) for k in keys) or SCPI_NAN
        if u in ("KEYS?", "CAT?"):
            return ",".join(keys)
        if u == "AGE?":
            return ",".join(f"{now - self.values[k][1]:.1f}" for k in keys)
        if u == "LINE?":
            return self.last_line[0]
        k = next((k for k in keys if k.upper() + "?" == u), None)
        if k is not None:
            return self.value_text(k, now)
        if u.endswith(":AGE?"):
            k = next((k for k in keys if k.upper() + ":AGE?" == u), None)
            if k is not None:
                return f"{now - self.values[k][1]:.1f}"
        return (f"ERROR: unknown query {q}. Use READ?, KEYS?, AGE?, LINE?, *IDN? "
                f"or one of {', '.join(k + '?' for k in keys) or '(no readings yet)'}")

    def _listen_write(self, data):
        """A query is answered from the stored readings; anything else goes to the device."""
        text = data.decode("latin-1").strip()
        if not text:
            return
        if text.endswith("?"):
            with self.lock:
                self._reply = self._answer(text)
            return

        def f():
            self._reply = None
            self.ser.write(text.encode("latin-1") + TERMS[self.write_termination])
            self.ser.flush()
        self._run(f)

    def _take_line(self, raw):
        line = raw.decode("latin-1").strip()
        if not line:
            return
        t = time.time()
        self.lines += 1
        self.last_line = (line, t)
        m = LISTEN_LINE_RE.match(line)
        if m:
            self.values[m.group(1)] = (m.group(2), t)
        elif LISTEN_NUM_RE.match(line):
            self.values["value"] = (line.strip(), t)

    def start_listener(self):
        if self.mode != "listen" or self.retired or (self._listener and self._listener.is_alive()):
            return
        self._listener = threading.Thread(target=self._listen_loop, name=f"listen-{self.name}",
                                          daemon=True)
        self._listener.start()

    def _listen_loop(self):
        buf, failing = bytearray(), False
        while self.mode == "listen" and not self.retired:
            with self.lock:
                if self.ser is None:
                    try:
                        self.open()
                        buf.clear()
                        failing = False
                    except (AdapterError, *SERIAL_ERRORS) as e:
                        if not failing:
                            log.error("%s: can't open %s: %s (retrying every 5 s)", self.name, self.port, e)
                            self.last_error = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}"
                        failing = True
                s = self.ser
            if s is None:
                time.sleep(5)
                continue
            try:
                chunk = s.read(256)
            except Exception as e:          # noqa: BLE001  unplugged, or closed by a settings change
                with self.lock:
                    if self.ser is s:
                        log.error("%s: serial error: %s", self.name, e)
                        self.serial_errors += 1
                        self.last_error = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {e}"
                        self.close()
                time.sleep(1)
                continue
            if not chunk:
                continue
            buf += chunk
            while True:
                i = min((j for j in (buf.find(b"\r"), buf.find(b"\n")) if j >= 0), default=-1)
                if i < 0:
                    break
                self._take_line(bytes(buf[:i]))
                del buf[:i + 1]
            if len(buf) > 4096:             # no line ends at all: wrong speed?
                del buf[:-256]


SERIALS = {}        # name -> SerialInstrument
RESERVED_PORTS = set()  # real paths of serial instrument ports: never probed for AR488s


ADAPTERS = {}       # "gpib0" -> AR488Adapter
NAME_RE = re.compile(r"^\s*(gpib\d+)\s*,\s*(\d+)\s*(?:,\s*\d+\s*)?$", re.I)
ALIASES = {}        # alias (lower case) -> "gpibN,addr"; managed by the web UI
STARTED_AT = time.time()
# ---- address allowlist ([security] allow) -------------------------------------
ALLOW_NETS = []         # networks allowed on VXI-11 and the web page
ALLOW_ACTIVE = False    # False: no [security] allow, everyone is accepted
_DENIED = {}            # (ip, what) -> last time it was logged
_DENIED_LOCK = threading.Lock()


def set_allow(entries):
    """[security] allow = ["192.168.1.0/24", ...]. Loopback is always allowed (jobs
    and the web console use it). A bad entry is skipped and logged, never widened."""
    global ALLOW_NETS, ALLOW_ACTIVE
    if isinstance(entries, str):
        entries = [entries]
    nets = []
    for e in entries or []:
        try:
            nets.append(ipaddress.ip_network(str(e).strip(), strict=False))
        except ValueError:
            log.error("[security] allow: %r is not an address or network; ignored", e)
    ALLOW_NETS, ALLOW_ACTIVE = nets, bool(entries)
    if ALLOW_ACTIVE:
        log.info("access limited to %s and loopback", ", ".join(map(str, nets)) or "nothing")


def client_allowed(ip, what="VXI-11"):
    if not ALLOW_ACTIVE:
        return True
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
        if getattr(a, "ipv4_mapped", None):
            a = a.ipv4_mapped
        ok = a.is_loopback or any(a in n for n in ALLOW_NETS)
    except ValueError:
        ok = False
    if not ok:
        now = time.monotonic()
        with _DENIED_LOCK:
            if now - _DENIED.get((ip, what), -1e9) > 600:
                _DENIED[(ip, what)] = now
                log.warning("refused %s connection from %s (not in [security] allow)", what, ip)
    return ok


LOCAL_NAMER = None  # port -> label for connections from 127.0.0.1 (set by jobs: "job: name")
JOB_EXCLUSIVE = None  # label -> bool: does that job keep its instruments to itself (set by jobs)

# A running job owns the instruments it uses: other clients get "device locked by
# another link" (VI_ERROR_RSRC_LOCKED) instead of interleaving commands with it.
OWNERS = {}           # instrument key -> [owner label, links of the owner using it]
USED = {}             # job label -> instrument keys it used (owned or shared)
OWNERS_LOCK = threading.Lock()


def owner_of(key):
    with OWNERS_LOCK:
        o = OWNERS.get(key)
        return o[0] if o else None


def release_owner(label):
    """Free every instrument a job owns (its run ended). Returns the keys of the
    instruments it used."""
    with OWNERS_LOCK:
        for k in [k for k, o in OWNERS.items() if o[0] == label]:
            del OWNERS[k]
        return sorted(USED.pop(label, ()))


def go_to_local(key):
    """Send go-to-local to one instrument (GTL, or the RS-232 local command)."""
    if key in SERIALS:
        SERIALS[key].simple("local")
    else:
        m = NAME_RE.match(key)
        ADAPTERS[m.group(1)].simple(int(m.group(2)), "++loc")


# ---- monitoring: per-instrument statistics, traffic trace, recent log -------
TRACE = collections.deque(maxlen=2000)     # newest last
TRACE_LOCK = threading.Lock()
_trace_seq = 0
STATS = {}                                 # "gpib0,16" -> dict
TRACE_DATA_MAX = 160                       # bytes of data kept per trace entry
EVENTS = collections.deque(maxlen=500)     # recent log records (time, level, message)


def note(name, client, op, sent=b"", got=b"", err=None, t0=None):
    """Record one instrument operation for the web UI (statistics + trace)."""
    global _trace_seq
    now = time.time()
    dur = time.monotonic() - t0 if t0 else 0.0
    with TRACE_LOCK:
        st = STATS.setdefault(name, {"ops": 0, "errors": 0, "bytes_out": 0, "bytes_in": 0,
                                     "last": 0.0, "last_client": "", "last_error": "",
                                     "recent": collections.deque(maxlen=64)})
        st["ops"] += 1
        st["bytes_out"] += len(sent)
        st["bytes_in"] += len(got)
        st["last"] = now
        st["last_client"] = client
        st["recent"].append(now)
        if err:
            st["errors"] += 1
            st["last_error"] = f"{time.strftime('%H:%M:%S')} {op}: {err}"
        _trace_seq += 1
        TRACE.append({"seq": _trace_seq, "t": now, "dev": name, "client": client, "op": op,
                      "sent": sent[:TRACE_DATA_MAX].decode("latin-1"), "sent_len": len(sent),
                      "got": got[:TRACE_DATA_MAX].decode("latin-1"), "got_len": len(got),
                      "err": err or "", "ms": round(dur * 1000, 1)})


class EventLogHandler(logging.Handler):
    def emit(self, record):
        try:
            EVENTS.append({"t": record.created, "level": record.levelname, "msg": record.getMessage()})
        except Exception:
            pass


VXI_ERRORS = {V.ERR_IO_TIMEOUT: "timeout", V.ERR_IO_ERROR: "I/O error",
              V.ERR_DEVICE_LOCKED_BY_ANOTHER_LINK: "locked"}


# ---- FIFO turns: each answer goes to the client that asked -----------------
FIFO_HOLD_S = 1.0          # [server] fifo_hold_s; 0 turns the FIFO off
SRQ_POLL_S = 0.1           # [server] srq_poll_ms: SRQ line check while a client waits for SRQ


class InstrumentTurn:
    """Queues the links (clients) of one instrument so query/answer pairs don't mix.

    A link that writes takes the instrument's turn and keeps it until it has
    read a complete answer (or its read times out). Other links wait in the
    order they arrived. A link that writes without reading back (a plain
    command) loses the turn once it has been idle for FIFO_HOLD_S, and a link
    that keeps writing while others wait goes to the back of the queue after
    FIFO_HOLD_S. Never held while waiting for the bus, so other instruments
    are not delayed.
    """

    def __init__(self, name):
        self.name = name
        self.cond = threading.Condition()
        self.owner = None
        self.waiters = collections.deque()
        self.in_flight = 0
        self.granted_at = 0.0
        self.idle_since = 0.0

    def _expired(self, now):
        return (self.owner is not None and self.in_flight == 0
                and now - self.idle_since >= FIFO_HOLD_S)

    def _release(self):
        self.owner = None
        self.cond.notify_all()

    def begin(self, who, timeout_s, may_yield=False):
        """Wait for this link's turn. False on timeout."""
        deadline = time.monotonic() + timeout_s
        with self.cond:
            now = time.monotonic()
            if self.owner is who:
                if not (may_yield and self.waiters and now - self.granted_at >= FIFO_HOLD_S):
                    self.in_flight += 1
                    return True
                self._release()                     # had it long enough: go to the back
            self.waiters.append(who)
            try:
                while True:
                    now = time.monotonic()
                    if self._expired(now):
                        log.debug("%s: turn of an idle client expired", self.name)
                        self._release()
                    if self.owner is None and self.waiters[0] is who:
                        self.waiters.popleft()
                        self.owner, self.granted_at, self.in_flight = who, now, 1
                        if self.waiters:
                            self.cond.notify_all()
                        return True
                    left = deadline - now
                    if left <= 0:
                        return False
                    wait = left
                    if self.owner is not None and self.in_flight == 0:
                        wait = min(wait, self.idle_since + FIFO_HOLD_S - now + 0.001)
                    self.cond.wait(max(wait, 0.001))
            finally:
                if who in self.waiters:              # timed out: leave the queue
                    self.waiters.remove(who)
                    self.cond.notify_all()

    def end(self, who, done=False):
        """An operation finished; done=True when the link's answer is complete."""
        with self.cond:
            if self.owner is not who:
                return
            self.in_flight -= 1
            self.idle_since = time.monotonic()
            if done and self.in_flight == 0:
                self._release()
            elif self.in_flight == 0:
                self.cond.notify_all()              # waiters recompute the idle deadline

    def drop(self, who):
        with self.cond:
            if who in self.waiters:
                self.waiters.remove(who)
            if self.owner is who:
                self._release()


TURNS = {}
TURNS_LOCK = threading.Lock()


def instrument_turn(name):
    with TURNS_LOCK:
        if name not in TURNS:
            TURNS[name] = InstrumentTurn(name)
        return TURNS[name]


# ---- service requests (SRQ) ----------------------------------------------------
# The AR488 can't interrupt the Pi, so while any client has SRQ enabled for an
# instrument on a bus, a watcher checks that bus's SRQ line (++srq). When it is
# asserted, the watcher serial-polls the instruments with SRQ enabled first, then
# the other known ones, until the line is released. The status byte of each
# instrument that requested service is kept (the poll cleared RQS on the
# instrument) and handed to the next serial poll of that instrument, as NI's
# autopoll does; its SRQ-enabled links get a device_intr_srq on their client's
# interrupt channel.
SRQ_KEEP_S = 600           # a kept status byte nobody reads is dropped after this
PENDING_STB = {}           # "gpib1,5" -> (status byte, time) from the watcher's poll
SRQ_LOCK = threading.Lock()
SRQ_WATCHERS = {}          # bus -> SrqWatcher


class SrqWatcher(threading.Thread):
    def __init__(self, adapter):
        super().__init__(daemon=True, name=f"srq-{adapter.name}")
        self.a = adapter
        self.links = set()                 # GpibDevice links with SRQ enabled
        self.cv = threading.Condition()
        self.dead = {}                     # addr -> time until which it isn't polled
        self.warned = 0.0

    def add(self, dev):
        with self.cv:
            self.links.add(dev)
            self.cv.notify()

    def remove(self, dev):
        with self.cv:
            self.links.discard(dev)

    def waiting(self, key):
        with self.cv:
            return sum(1 for d in self.links if d.device_name == key)

    def run(self):
        while True:
            with self.cv:
                while not self.links:
                    self.cv.wait()
            try:
                if self.a.srq_line():
                    self.service()
                else:
                    time.sleep(SRQ_POLL_S)
            except Exception as e:         # adapter unplugged, serial error: try later
                log.warning("%s: SRQ watch: %s", self.a.name, e)
                time.sleep(5)

    def service(self):
        with self.cv:
            links = list(self.links)
        mine = sorted({d.addr for d in links})
        with TRACE_LOCK:
            known = {int(k.split(",")[1]) for k in STATS if k.startswith(self.a.name + ",")}
        now = time.monotonic()
        for addr in mine + sorted(known - set(mine)):
            if self.dead.get(addr, 0) > now:
                continue
            key = f"{self.a.name},{addr}"
            t0 = time.monotonic()
            try:
                stb = self.a.spoll(addr)
            except (ReadTimeout, AdapterError) as e:
                log.info("%s: no answer to the serial poll for SRQ (%s); skipped for 10 min", key, e or "timeout")
                self.dead[addr] = now + 600
                continue
            if not stb & 0x40:
                continue
            with SRQ_LOCK:
                PENDING_STB[key] = (stb, time.time())
            note(key, "gateway", "srq", got=str(stb).encode(), t0=t0)
            targets = [d for d in links if d.addr == addr]
            for d in targets:
                d.deliver_srq()
            if not targets:
                log.info("%s: service request (status byte %d) with no client waiting for it; "
                         "kept for its next serial poll", key, stb)
            if not self.a.srq_line():
                return
        if time.monotonic() - self.warned > 600:
            self.warned = time.monotonic()
            log.warning("%s: SRQ is asserted but no known instrument requests service; "
                        "checking every 5 s", self.a.name)
        time.sleep(5)


def srq_watcher(adapter):
    with SRQ_LOCK:
        w = SRQ_WATCHERS.get(adapter.name)
        if w is None:
            w = SRQ_WATCHERS[adapter.name] = SrqWatcher(adapter)
            w.start()
        return w


def srq_waiting(key):
    """Links with SRQ enabled for this instrument (web page)."""
    w = SRQ_WATCHERS.get(key.split(",")[0])
    return w.waiting(key) if w else 0


class PortWatcher(threading.Thread):
    """Notices unplugged adapters and reconnects them once they're back, so the
    first command after a replug works and the status is true."""
    CHECK_S = 2.0
    DELAYS = (3, 5, 10, 20, 30, 60)     # s before each attempt; the last one repeats

    def __init__(self):
        super().__init__(daemon=True, name="port-watcher")
        self.lost = {}                  # device -> [attempts, time of the next one]

    def check(self):
        devs = [*ADAPTERS.values(), *(s for s in list(SERIALS.values()) if s.mode != "listen")]
        # close every dead port first: a new device can get a dead one's name, which
        # would otherwise still count as in use
        for d in devs:
            if port_gone(d.ser) and d.lock.acquire(blocking=False):
                try:
                    if port_gone(d.ser):
                        log.warning("%s: unplugged", d.name)
                        d.last_error = f"{time.strftime('%Y-%m-%d %H:%M:%S')} unplugged"
                        d.close()
                        self.lost[d] = [0, time.monotonic() + self.DELAYS[0]]
                finally:
                    d.lock.release()
        for d, st in list(self.lost.items()):
            if d.ser is not None or d not in devs:
                del self.lost[d]
            elif time.monotonic() >= st[1] and d.lock.acquire(blocking=False):
                try:
                    if d.ser is None:
                        d.open()
                    del self.lost[d]
                except Exception as e:  # noqa: BLE001  not back yet
                    st[0] += 1
                    if st[0] == 1:
                        log.warning("%s: can't reconnect yet: %s (still trying)", d.name, e)
                    st[1] = time.monotonic() + self.DELAYS[min(st[0], len(self.DELAYS) - 1)]
                finally:
                    d.lock.release()

    def run(self):
        while True:
            time.sleep(self.CHECK_S)
            try:
                self.check()
            except Exception:           # noqa: BLE001
                log.exception("port watcher")


class GpibDevice(Vxi11.InstrumentDevice):
    """VXI-11 link to one primary address on one AR488 bus.
    One instance per link; all links to the same address share one InstrumentTurn."""

    def device_init(self):
        m = NAME_RE.match(self.device_name)
        self.adapter = ADAPTERS[m.group(1).lower()]
        self.addr = int(m.group(2))
        self.pending = b""
        self.turn = instrument_turn(self.device_name)
        self.write_ended = True     # last write carried END (message complete)

    def device_close(self):
        self.turn.drop(self)
        if self.srq_enabled:
            self.device_enable_srq(False, None)
        if getattr(self, "_owns", False):
            with OWNERS_LOCK:
                o = OWNERS.get(self.device_name)
                if o and o[0] == self.client:
                    o[1] -= 1
                    if o[1] <= 0:
                        del OWNERS[self.device_name]
            self._owns = False

    def _owner_check(self):
        """None if this link may use the instrument, else the VXI-11 error. A job's
        link claims the instrument for the job (unless the job shares)."""
        label = self.client
        if label.startswith("job: "):
            with OWNERS_LOCK:
                USED.setdefault(label, set()).add(self.device_name)
        if label.startswith("job: ") and (JOB_EXCLUSIVE is None or JOB_EXCLUSIVE(label)):
            if not getattr(self, "_owns", False):
                with OWNERS_LOCK:
                    o = OWNERS.setdefault(self.device_name, [label, 0])
                    if o[0] == label:
                        o[1] += 1
                        self._owns = True
                        log.info("%s: in use by %s", self.device_name, label)
        owner = owner_of(self.device_name)
        if owner and owner != label:
            return V.ERR_DEVICE_LOCKED_BY_ANOTHER_LINK
        return None

    @property
    def client(self):
        """Who uses this link, for monitoring: client IP, or a label (web console, logger)."""
        label = getattr(self, "client_label", None)
        if label:
            return label
        addr = getattr(self, "client_address", None)
        if addr and addr[0].startswith("127.") and LOCAL_NAMER and label is None:
            # a job on this Pi: name it after the job (looked up once per link)
            self.client_label = LOCAL_NAMER(addr[1]) or ""
            return self.client_label or addr[0]
        return addr[0] if addr else "?"

    def _note(self, op, t0, sent=b"", got=b"", r=None):
        note(self.device_name, self.client, op, sent, got,
             VXI_ERRORS.get(r, f"error {r}") if r not in (None, V.ERR_NO_ERROR) else None, t0)

    @contextlib.contextmanager
    def _turn(self, io_timeout, may_yield=False):
        """Yields False if the turn didn't come within the client's timeout.
        The body sets self._done = True when this link's exchange is complete."""
        self._done = False
        if FIFO_HOLD_S <= 0:
            yield True
            return
        if not self.turn.begin(self, max(io_timeout, 1) / 1000, may_yield):
            log.info("%s: timed out waiting for other clients' queries", self.device_name)
            yield False
            return
        try:
            yield True
        finally:
            self.turn.end(self, self._done)

    # --- backend: what actually talks to the instrument (SerialDevice overrides these)
    def _b_write(self, data, end, timeout_s=None):
        self.adapter.write(self.addr, data, end, timeout_s)

    def _b_read(self, timeout_s):
        return self.adapter.read(self.addr, timeout_s)

    def _b_stb(self):
        return self.adapter.spoll(self.addr)

    def _b_simple(self, op):
        self.adapter.simple(self.addr, {"clear": "++clr", "trigger": "++trg", "local": "++loc"}[op])

    def _guard(self, fn, *a):
        try:
            return fn(*a)
        except NotSupported:
            return V.ERR_OPERATION_NOT_SUPPORTED
        except ReadTimeout:
            return V.ERR_IO_TIMEOUT
        except WriteTimeout as e:
            log.warning("%s", e)
            return V.ERR_IO_TIMEOUT
        except AdapterError as e:
            log.error("%s: %s", self.device_name, e)
            return V.ERR_IO_ERROR
        except Exception:
            log.exception("%s: unexpected error", self.device_name)
            return V.ERR_IO_ERROR

    def device_write(self, opaque_data, flags, io_timeout):
        log.debug("%s <- %r", self.device_name, opaque_data[:200])
        t0 = time.monotonic()
        r = self._owner_check() or self._device_write(opaque_data, flags, io_timeout)
        self._note("write", t0, sent=opaque_data, r=r)
        return r

    def _device_write(self, opaque_data, flags, io_timeout):
        end = bool(flags & V.OP_FLAG_END)
        # a link writing again while others wait yields its turn, but never
        # in the middle of a message split over several writes
        with self._turn(io_timeout, may_yield=self.write_ended) as ok:
            if not ok:
                return V.ERR_IO_TIMEOUT
            self.pending = b""
            r = self._guard(self._b_write, opaque_data, end, max(io_timeout, 1) / 1000)
            self.write_ended = end
            if r is not None:
                self._done = True
        return V.ERR_NO_ERROR if r is None else r

    def device_read(self, request_size, term_char, flags, io_timeout):
        if self.pending:            # rest of an answer already fetched for this link
            return self._deliver(request_size)
        t0 = time.monotonic()
        busy = self._owner_check()
        r = (busy, 0, b"") if busy else self._device_read(request_size, io_timeout)
        self._note("read", t0, got=self.pending if r[0] == V.ERR_NO_ERROR else b"", r=r[0])
        if r[0] != V.ERR_NO_ERROR:
            return r
        return self._deliver(request_size)

    def _device_read(self, request_size, io_timeout):
        with self._turn(io_timeout) as ok:
            if not ok:
                return V.ERR_IO_TIMEOUT, 0, b""
            try:
                self.pending = self._b_read(max(io_timeout, 1) / 1000)
            except ReadTimeout:
                self._done = True
                return V.ERR_IO_TIMEOUT, 0, b""
            except AdapterError as e:
                self._done = True
                log.error("%s: %s", self.device_name, e)
                return V.ERR_IO_ERROR, 0, b""
            log.debug("%s -> %r", self.device_name, self.pending[:200])
            # the whole answer is now in this link's buffer: the instrument is free
            self._done = True
        return V.ERR_NO_ERROR, 0, b""

    def _deliver(self, request_size):
        data, self.pending = self.pending[:request_size], self.pending[request_size:]
        reason = Vxi11.ReadRespReason.REQCNT if self.pending else Vxi11.ReadRespReason.END
        return V.ERR_NO_ERROR, reason, data

    def device_readstb(self, flags, io_timeout):
        t0 = time.monotonic()
        busy = self._owner_check()
        if busy:
            self._note("stb", t0, r=busy)
            return busy, 0
        with SRQ_LOCK:
            kept = PENDING_STB.pop(self.device_name, None)
        if kept and time.time() - kept[1] < SRQ_KEEP_S:
            # the SRQ watcher's poll already took this status byte from the instrument
            self._note("stb", t0, got=f"{kept[0]} (from the SRQ poll)".encode())
            return V.ERR_NO_ERROR, kept[0]
        try:
            stb = self._b_stb()
            self._note("stb", t0, got=str(stb).encode())
            return V.ERR_NO_ERROR, stb
        except NotSupported:
            return V.ERR_OPERATION_NOT_SUPPORTED, 0
        except (AdapterError, ReadTimeout) as e:
            log.error("%s: %s", self.device_name, e or "timeout")
            self._note("stb", t0, r=V.ERR_IO_ERROR)
            return V.ERR_IO_ERROR, 0

    def device_clear(self, flags, io_timeout):
        busy = self._owner_check()
        if busy:
            return busy
        self.pending = b""
        self.write_ended = True
        with SRQ_LOCK:
            PENDING_STB.pop(self.device_name, None)
        with self._turn(io_timeout) as ok:
            if not ok:
                return V.ERR_IO_TIMEOUT
            t0 = time.monotonic()
            r = self._guard(self._b_simple, "clear")
            self._done = True       # clear ends any exchange in progress
            self._note("clear", t0, r=r)
        return V.ERR_NO_ERROR if r is None else r

    def device_trigger(self, flags, io_timeout):
        busy = self._owner_check()
        if busy:
            return busy
        # a trigger usually produces a reading for this link: take the turn
        with self._turn(io_timeout) as ok:
            if not ok:
                return V.ERR_IO_TIMEOUT
            t0 = time.monotonic()
            r = self._guard(self._b_simple, "trigger")
            if r is not None:
                self._done = True
            self._note("trigger", t0, r=r)
        return V.ERR_NO_ERROR if r is None else r

    def device_local(self, flags, io_timeout):
        busy = self._owner_check()
        if busy:
            return busy
        t0 = time.monotonic()
        r = self._guard(self._b_simple, "local")
        self._note("local", t0, r=r)
        return V.ERR_NO_ERROR if r is None else r

    def device_remote(self, flags, io_timeout):
        return V.ERR_NO_ERROR       # AR488 holds REN asserted; addressing = remote

    def device_enable_srq(self, enable, handle):
        was = self.srq_enabled
        self.srq_enabled, self.srq_handle = bool(enable), (handle if enable else None)
        w = srq_watcher(self.adapter)
        (w.add if enable else w.remove)(self)
        if bool(enable) != was:
            log.info("%s: SRQ %s by %s", self.device_name, "enabled" if enable else "disabled", self.client)
        return V.ERR_NO_ERROR

    def deliver_srq(self):
        """Tell this link's client that its instrument requested service."""
        intr = getattr(getattr(self, "srq_conn", None), "intr", None)
        if not self.srq_enabled:
            return
        if intr is None:
            log.info("%s: SRQ for %s, which has no interrupt channel", self.device_name, self.client)
            return
        try:
            intr.signal_intr_srq(self.srq_handle)
            log.debug("%s: SRQ signalled to %s", self.device_name, self.client)
        except OSError as e:
            log.warning("%s: can't signal SRQ to %s: %s", self.device_name, self.client, e)


class SerialDevice(GpibDevice):
    """VXI-11 link to an RS-232 instrument. Same queueing, locks and monitoring as
    a GPIB instrument; only the backend differs."""

    def device_init(self):
        self.inst = SERIALS[self.device_name]
        self.pending = b""
        self.turn = instrument_turn(self.device_name)
        self.write_ended = True

    def _b_write(self, data, end, timeout_s=None):
        self.inst.write(data, end)

    def _b_read(self, timeout_s):
        return self.inst.read(timeout_s)

    def _b_stb(self):
        return self.inst.stb()

    def _b_simple(self, op):
        self.inst.simple(op)

    def device_remote(self, flags, io_timeout):
        if self.inst.remote_cmd:
            r = self._guard(self.inst.command, self.inst.remote_cmd)
            return V.ERR_NO_ERROR if r is None else r
        return V.ERR_NO_ERROR

    def device_enable_srq(self, enable, handle):
        return V.ERR_OPERATION_NOT_SUPPORTED    # RS-232 has no SRQ line


class GatewayInfoDevice(Vxi11.InstrumentDevice):
    """inst0: identifies the gateway and lists its buses."""

    def device_init(self):
        self.result = b""

    def device_enable_srq(self, enable, handle):
        return V.ERR_OPERATION_NOT_SUPPORTED

    def device_write(self, opaque_data, flags, io_timeout):
        cmd = opaque_data.decode("ascii", "replace").strip().upper()
        if cmd == "*IDN?":
            self.result = f"AR488-VXI11,Gateway,{os.uname().nodename},{VERSION}\n"
        elif cmd in ("*DEVICE_LIST?", "INTERFACES?"):
            self.result = ",".join(f"{n}={a.current_port or 'NOT FOUND'}" for n, a in sorted(ADAPTERS.items())) + "\n"
        elif cmd == "SERIAL?":
            self.result = ";".join(f"{n}={s.port},{s.settings_text}" for n, s in sorted(SERIALS.items())) + "\n"
        elif cmd == "VERSIONS?":
            self.result = ";".join(f"{n}={a.version}" for n, a in sorted(ADAPTERS.items())) + "\n"
        elif cmd.startswith("LISTENERS?"):
            # LISTENERS?            -> gpib0=16;gpib1=9,22
            # LISTENERS? gpib1      -> gpib1=9,22
            want = cmd[len("LISTENERS?"):].strip().lower()

            def scan(n, a):
                try:
                    return f"{n}=" + ",".join(a.find_listeners())
                except AdapterError as e:
                    log.info("%s", e)
                    return f"{n}=UNSUPPORTED" if "not supported" in str(e) else f"{n}=ERROR"

            buses = [(n, a) for n, a in sorted(ADAPTERS.items()) if not want or n == want]
            with ThreadPoolExecutor(max(1, len(buses))) as pool:     # all buses at once
                parts = list(pool.map(lambda na: scan(*na), buses))
            self.result = (";".join(parts) if parts else f"ERROR: no interface {want}") + "\n"
        elif cmd.startswith(("TRIGGER ", "LOCAL ", "OWNER?")):
            verb, _, args = cmd.partition(" ")
            if verb == "OWNER?":
                args = cmd[len("OWNER?"):]
            names = [n.strip().lower() for n in args.replace(";", ",").split(",") if n.strip()]
            try:
                self.result = self._instrument_command(verb, names) + "\n"
            except (KeyError, AdapterError, ReadTimeout, NotSupported) as e:
                self.result = f"ERROR: {e}\n"
        else:
            self.result = ("ERROR: supported: *IDN?, INTERFACES?, VERSIONS?, LISTENERS? [gpibN], "
                           "SERIAL?, TRIGGER name,..., LOCAL name|gpibN,..., OWNER? name\n")
        self.result = self.result.encode()
        return V.ERR_NO_ERROR

    @property
    def client(self):
        addr = getattr(self, "client_address", None)
        if addr and addr[0].startswith("127.") and LOCAL_NAMER:
            return LOCAL_NAMER(addr[1]) or addr[0]
        return addr[0] if addr else "?"

    def _instrument_command(self, verb, names):
        """TRIGGER: GET to every named instrument (one adapter command per bus, buses
        in parallel). LOCAL: go to local (a bus name: every instrument on it).
        OWNER?: the job that owns each instrument, or NONE."""
        if not names:
            raise KeyError("no instrument given")
        reg = IS.Vxi11Server._device_registry
        if verb == "LOCAL":
            buses = [n for n in names if n in ADAPTERS]
            keys = [reg.resolve(n) for n in names if n not in ADAPTERS]
        else:
            buses, keys = [], [reg.resolve(n) for n in names]
        if verb == "OWNER?":
            return ";".join(owner_of(k) or "NONE" for k in keys)
        me = self.client
        busy = [f"{k} ({owner_of(k)})" for k in keys if owner_of(k) not in (None, me)]
        if busy:
            return "ERROR: busy: " + ", ".join(busy)
        if verb == "TRIGGER":
            per_bus = {}
            for k in keys:
                if k in SERIALS:
                    per_bus.setdefault(k, None)
                else:
                    m = NAME_RE.match(k)
                    per_bus.setdefault(m.group(1), []).append(int(m.group(2)))

            def fire(item):
                bus, addrs = item
                if addrs is None:
                    SERIALS[bus].simple("trigger")
                else:
                    ADAPTERS[bus].trigger_group(addrs)
            with ThreadPoolExecutor(max(1, len(per_bus))) as pool:
                list(pool.map(fire, per_bus.items()))
            note("inst0", me, "trigger", ",".join(keys).encode(), b"", None, time.monotonic())
            return "OK"
        for k in keys:                              # LOCAL
            go_to_local(k)
        for b in buses:
            ADAPTERS[b].local_all()
        return "OK"

    def device_read(self, request_size, term_char, flags, io_timeout):
        data, self.result = self.result[:request_size], self.result[request_size:]
        reason = Vxi11.ReadRespReason.REQCNT if self.result else Vxi11.ReadRespReason.END
        return V.ERR_NO_ERROR, reason, data


class GatewayRegistry(IS.DeviceRegistry):
    """Resolves 'inst0' and any 'gpibN,addr' name on the fly."""

    def __init__(self):
        self._registry = {}
        self._lock = threading.Lock()   # create_links arrive on parallel threads

    def register(self, name, device_class):
        self._registry[name] = IS.DeviceItem(device_class)
        self._registry[name].lock = IS.DeviceLock(name)

    def directory(self):
        return [f"{n},<addr>" for n in sorted(ADAPTERS)]

    def resolve(self, name):
        """'gpibN,addr' (canonical) for an instrument name or alias; KeyError if unknown."""
        key = name.strip().lower()
        if key == "inst0":
            return key
        key = ALIASES.get(key, key)
        if key in SERIALS:
            return key
        m = NAME_RE.match(key)
        if not m or m.group(1) not in ADAPTERS or not 0 <= int(m.group(2)) <= 30:
            raise KeyError(name)
        return f"{m.group(1)},{int(m.group(2))}"

    def lock_of(self, key):
        """The shared DeviceLock of an instrument (created if needed)."""
        with self._lock:
            if key not in self._registry:
                self.register(key, SerialDevice if key in SERIALS else GpibDevice)
            return self._registry[key].lock

    def factory(self, name):
        key = name.strip().lower()
        key = ALIASES.get(key, key)
        if key in SERIALS:
            with self._lock:
                if key not in self._registry or self._registry[key].device_class is not SerialDevice:
                    self.register(key, SerialDevice)
                item = self._registry[key]
            dev = item.device_class(key, item.lock)
            dev.device_list = self.directory()
            return dev
        if key != "inst0":
            m = NAME_RE.match(key)
            if not m or m.group(1) not in ADAPTERS or not 0 <= int(m.group(2)) <= 30:
                log.info("create_link for unknown device %r", name)
                raise KeyError(name)
            key = f"{m.group(1)},{int(m.group(2))}"
        with self._lock:
            if key not in self._registry:
                self.register(key, GpibDevice)
            item = self._registry[key]
        dev = item.device_class(key, item.lock)
        dev.device_list = self.directory()
        return dev


def load_config(path):
    cfg = {}
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    ifaces = cfg.get("interface", [])
    if not ifaces:
        # auto-detect every AR488: named ones by their stored name, unnamed
        # ones get the next free gpibN, pinned to their physical USB port
        with DISCOVERY_LOCK:
            found = discover()
        names = {n.lower() for _, n, _ in found.values() if n}
        ifaces = [{"name": n} for n in sorted(names)]
        i = 0
        for p, (_, n, _) in sorted(found.items()):
            if not n:
                while f"gpib{i}" in names:
                    i += 1
                names.add(f"gpib{i}")
                ifaces.append({"name": f"gpib{i}", "port": p})
        log.info("no [[interface]] in config, auto-detected %d adapter(s)", len(ifaces))
    return cfg.get("server", {}), ifaces


def load_serial_section(path):
    """The [[serial]] entries of the config file."""
    try:
        with open(path, "rb") as f:
            return [dict(x) for x in tomllib.load(f).get("serial", [])]
    except (OSError, tomllib.TOMLDecodeError):
        return []


def add_serial(cfg):
    """Create (not yet open) a serial instrument from a config dict. ValueError if invalid."""
    cfg = {k: v for k, v in cfg.items() if v is not None}
    errs = serial_config_errors(cfg)
    if errs:
        raise ValueError(f"serial {cfg.get('name')!r}: " + "; ".join(errs))
    name = cfg.pop("name").lower()
    if name in SERIALS or name in ALIASES:
        raise ValueError(f"serial {name!r}: name already in use")
    s = SerialInstrument(name, **cfg)
    SERIALS[name] = s
    return s


def load_web_section(path, table="web"):
    """A table of the config file: [web], [jobs] or [security]."""
    try:
        with open(path, "rb") as f:
            return tomllib.load(f).get(table, {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="/etc/ar488-vxi11.toml")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    ev = EventLogHandler(logging.INFO)
    logging.getLogger("ar488-vxi11").addHandler(ev)
    logging.getLogger("webui").addHandler(ev)
    # serial instrument ports are reserved before anything probes for AR488s
    serial_cfgs = load_serial_section(args.config)
    RESERVED_PORTS.update(os.path.realpath(str(c.get("port", ""))) for c in serial_cfgs if c.get("port"))
    server_cfg, ifaces = load_config(args.config)
    web_cfg = load_web_section(args.config)
    set_allow(load_web_section(args.config, "security").get("allow", []))
    IS.ACCESS_CHECK = client_allowed
    import webui
    state = webui.State(web_cfg.get("state_dir"))
    server_cfg, ifaces = state.apply_overrides(server_cfg, ifaces)
    serial_cfgs = state.apply_serial(serial_cfgs)
    RESERVED_PORTS.update(os.path.realpath(str(c.get("port", ""))) for c in serial_cfgs if c.get("port"))
    for c in serial_cfgs:
        try:
            add_serial(c)
        except ValueError as e:
            log.error("%s", e)
    ALIASES.update({k: v for k, v in state.aliases().items() if k not in SERIALS})
    for s in SERIALS.values():
        if s.mode == "listen":
            s.start_listener()
            continue
        try:
            with s.lock:
                s.open()
        except Exception as e:
            log.error("%s: can't open %s: %s (will retry on first access)", s.name, s.port, e)
    if not args.verbose:
        logging.getLogger().setLevel(server_cfg.get("log_level", "INFO").upper())
    global FIFO_HOLD_S
    FIFO_HOLD_S = float(server_cfg.get("fifo_hold_s", FIFO_HOLD_S))
    global SRQ_POLL_S
    SRQ_POLL_S = max(0.02, float(server_cfg.get("srq_poll_ms", SRQ_POLL_S * 1000)) / 1000)
    for lib in ("vxi11_server", "vxi11_server.rpc", "vxi11_server.instrument_server",
                "vxi11_server.instrument_device", "vxi11_server.vxi11"):
        logging.getLogger(lib).setLevel(logging.DEBUG if args.verbose else logging.WARNING)

    for i in ifaces:
        a = AR488Adapter(i["name"].lower(), i.get("port"), i.get("baud"),
                         i.get("reset_delay", 2.5), i.get("ifc_on_open", True),
                         i.get("no_eoi", []), i.get("auto_no_eoi", True),
                         i.get("no_eoi_tmo_ms", NO_EOI_TMO_MS))
        ADAPTERS[a.name] = a
        try:
            a.open()
        except Exception as e:      # keep going; it will be retried on first use
            log.error("%s: %s (will retry on first access)", a.name, e)
            a.close()
    if not ADAPTERS and not SERIALS:
        log.error("no adapters or serial instruments configured or found")
        return 1

    IS.Vxi11Server._device_registry = GatewayRegistry()
    PortWatcher().start()
    server = Vxi11.InstrumentServer(GatewayInfoDevice)
    server.listen()
    log.info("VXI-11 gateway up: %s", ", ".join(
        [f"{n} -> {a.current_port or 'NOT FOUND'}" for n, a in sorted(ADAPTERS.items())] +
        [f"{n} -> {s.current_port or 'NOT OPEN'} (RS-232 {s.settings_text})" for n, s in sorted(SERIALS.items())]))
    webui.bind_gateway(sys.modules[__name__], state, args.config)
    try:
        import jobs
        jobs.start(webui, state, load_web_section(args.config, "jobs"))
        global LOCAL_NAMER
        LOCAL_NAMER = jobs.label_for_port
    except Exception:
        jobs = None
        log.exception("jobs failed to start (VXI-11 keeps running)")
    webui.configure(web_cfg)
    if web_cfg.get("enabled", True):
        try:
            webui.start(sys.modules[__name__], state, args.config, server_cfg,
                        web_cfg.get("bind", "0.0.0.0"), int(web_cfg.get("port", 8080)))
        except Exception:
            log.exception("web interface failed to start (VXI-11 keeps running)")

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    stop.wait()
    if jobs:
        jobs.shutdown()             # they stay active and resume at the next start
    try:
        server.close()
    except OSError as e:
        # at system shutdown rpcbind may already be gone: nothing to unregister from
        log.info("portmapper unregister skipped: %s", e)
    for a in list(ADAPTERS.values()) + list(SERIALS.values()):
        a.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
