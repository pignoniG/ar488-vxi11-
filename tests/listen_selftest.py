#!/usr/bin/env python3
"""Self-test of listen mode for [[serial]] instruments, on a pseudo-terminal
(no hardware): a fake device prints key=value lines by itself, the gateway keeps
the latest of each and answers queries from them.

    python3 tests/listen_selftest.py
"""
import os
import sys
import time
import tty

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ar488_vxi11 as G  # noqa: E402

FAILS = []


def check(what, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL"), what, repr(got), "" if ok else f"(wanted {want!r})")
    if not ok:
        FAILS.append(what)


def ask(s, q):
    s.write(q.encode())
    return s.read(1).decode().rstrip("\n")


def main():
    master, slave = os.openpty()
    tty.setraw(slave)
    port = os.ttyname(slave)
    s = G.add_serial({"name": "lsn", "port": port, "mode": "listen", "stale_s": 1.5,
                      "description": "fake sensors"})
    s.start_listener()
    time.sleep(0.3)

    check("before any data READ?", ask(s, "READ?"), G.SCPI_NAN)
    os.write(master, b"t10=+1.0\n\rt2=+18.25   \n\rt1=-0.5\r\n")
    os.write(master, b"junk line\n")
    time.sleep(0.6)
    check("natural key order", ask(s, "KEYS?"), "t1,t2,t10")
    check("READ?", ask(s, "READ?"), "-0.5,+18.25,+1.0")
    check("one key, any case", ask(s, "T2?"), "+18.25")
    check("LINE?", ask(s, "LINE?"), "junk line")
    check("*IDN?", ask(s, "*IDN?"), "AR488-VXI11,lsn listener,0,fake sensors")
    check("unknown query", ask(s, "t9?").startswith("ERROR: unknown query t9?"), True)

    os.write(master, b"t2: 19.5\n")         # "key: value" too, and updates win
    time.sleep(0.4)
    check("updated value", ask(s, "t2?"), "19.5")
    os.write(master, b"42.125\n")           # bare number -> key "value"
    time.sleep(0.4)
    check("bare number", ask(s, "value?"), "42.125")

    try:
        s.read(1)
        check("read without query times out", False, True)
    except G.ReadTimeout:
        check("read without query times out", True, True)

    s.write(b"SET 5")                       # not a query: goes to the device
    time.sleep(0.3)
    check("command passed to device", os.read(master, 100), b"SET 5\n")

    time.sleep(1.5)
    os.write(master, b"t1=7\n")
    time.sleep(0.4)
    check("stale values read as NaN", ask(s, "READ?"), f"7,{G.SCPI_NAN},{G.SCPI_NAN},{G.SCPI_NAN}")  # t1,t2,t10,value
    ages = [float(x) for x in ask(s, "AGE?").split(",")]
    check("AGE?", ages[0] < 1 and ages[1] > 1.5, True)

    try:
        s.stb()
        check("stb not supported", False, True)
    except G.NotSupported:
        check("stb not supported", True, True)

    check("config errors", G.serial_config_errors({"name": "x1", "port": "/dev/x", "mode": "talk",
                                                   "stale_s": -1}),
          ["mode: query or listen", "stale_s: 0 or more"])

    s.retired = True
    s.close()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
