#!/usr/bin/env python3
"""Self-test of unplug/replug handling without hardware.

    python3 tests/replug_selftest.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ar488_vxi11 as G  # noqa: E402

FAILS = []


def check(what, ok):
    print("ok  " if ok else "FAIL", what)
    if not ok:
        FAILS.append(what)


class FakePort:
    """An open file standing in for a tty; unplug() removes its directory entry."""
    def __init__(self):
        fd, self.path = tempfile.mkstemp()
        self.f = os.fdopen(fd)

    def fileno(self):
        return self.f.fileno()

    def unplug(self):
        os.unlink(self.path)

    def close(self):
        self.f.close()


def main():
    plugged = {"gpib0": True, "gpib1": True}
    ports = []

    def fake_open(self):
        if not plugged[self.name]:
            raise G.AdapterError("no adapter found")
        self.close()
        # as in the real open(): a port name still in use elsewhere is refused
        if "/dev/ttyX" + self.name[-1] in G.PORTS_IN_USE:
            raise G.AdapterError("port in use")
        self._real = "/dev/ttyX" + self.name[-1]
        G.PORTS_IN_USE.add(self._real)
        self.ser = FakePort()
        ports.append(self.ser)
        self.opens += 1
    G.AR488Adapter.open = fake_open
    a, b = G.AR488Adapter("gpib0", None), G.AR488Adapter("gpib1", None)
    G.ADAPTERS.update(gpib0=a, gpib1=b)
    a.open()
    b.open()
    w = G.PortWatcher()
    w.DELAYS = (0, 0)
    check("no device is not 'gone'", not G.port_gone(None))
    check("a live port is left alone", (w.check(), a.opens, b.opens)[1:] == (1, 1))

    a.ser.unplug()
    b.ser.unplug()
    plugged["gpib1"] = False
    w.check()
    check("replugged adapter reconnects by itself", a.ser is not None and a.opens == 2)
    check("missing adapter shows as not connected", b.ser is None and b in w.lost)
    w.check()
    check("still missing: keeps trying", b.ser is None and w.lost[b][0] == 2)
    plugged["gpib1"] = True
    w.check()
    check("reconnects once it's back", b.ser is not None and b.opens == 2 and not w.lost)

    a.ser.unplug()
    check("first command after a replug works", a._run(lambda: "reply") == "reply" and a.opens == 3)

    a.ser.unplug()
    with a.lock:
        w.check()
        check("a bus in use is not touched", a.opens == 3 and a.ser is not None)
    w.check()
    check("and is reconnected afterwards", a.opens == 4)
    for p in ports:
        if os.path.exists(p.path):
            os.unlink(p.path)
    print("ALL PASSED" if not FAILS else f"FAILED: {FAILS}")
    return bool(FAILS)


if __name__ == "__main__":
    sys.exit(main())
