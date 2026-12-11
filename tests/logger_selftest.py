#!/usr/bin/env python3
"""Self-test of query-logger jobs without hardware: LoggerRunner against a fake
instrument. Checks that each number of a reply goes into its own named column,
SCPI not-a-number is logged as empty, and a resumed run keeps its file's columns.

    python3 tests/logger_selftest.py
"""
import csv
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import jobs  # noqa: E402

FAILS = []


def check(what, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL"), what, repr(got), "" if ok else f"(wanted {want!r})")
    if not ok:
        FAILS.append(what)


class FakeW(types.SimpleNamespace):
    """The bits of webui a LoggerRunner uses; replies come from a list."""
    class IOError_(Exception):
        pass

    def __init__(self, replies):
        super().__init__(replies=list(replies), sent=[])

    def make_device(self, resource, label):
        return "key", types.SimpleNamespace(device_close=lambda: None)

    def unescape(self, s):
        return s.encode()

    def dev_io(self, dev, op, data, tmo):
        self.sent.append((op, data))
        if op == "query":
            r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
            return r.encode(), None
        return None, None


def run_logger(cfg, rdir, replies, n):
    jobs.W = FakeW(replies)
    r = jobs.LoggerRunner({"id": "abcd0123", "name": "t", "resource": "x", "query": "READ?",
                           "interval_s": 0.2, "timeout_s": 1, **cfg}, rdir, False)
    r.start()
    t = time.time() + 10
    while r.count < n and time.time() < t:
        time.sleep(0.05)
    r.terminate()
    r.join(5)
    with open(os.path.join(rdir, "data.csv"), newline="") as f:
        return list(csv.reader(f)), r


def main():
    check("columns: default", jobs.parse_columns(""), ["value"])
    check("columns: list", jobs.parse_columns(" t1, t2 t3;t4 "), ["t1", "t2", "t3", "t4"])
    for bad in ("t1, t1", "time", "1abc", "a-b"):
        try:
            jobs.parse_columns(bad)
            check(f"columns: {bad!r} refused", False, True)
        except ValueError:
            check(f"columns: {bad!r} refused", True, True)
    check("values", jobs.reply_values("+18.60,9.91E37,-1e-3", 4), [18.6, None, -0.001, None])

    d = tempfile.mkdtemp(prefix="gw-logger-")
    rows, r = run_logger({"columns": "t1, t2, t3, t4"}, d,
                         ["+18.60,+18.65,+18.65,+19.00", "+18.70,9.91E37,+18.65,+19.05"], 2)
    check("header", rows[0], ["time", "t1", "t2", "t3", "t4", "reply", "local_time"])
    check("row 1", rows[1][1:6], ["18.6", "18.65", "18.65", "19.0", "+18.60,+18.65,+18.65,+19.00"])
    check("row 2: NaN logged empty", rows[2][1:5], ["18.7", "", "18.65", "19.05"])
    check("no errors", r.errors, 0)

    # resumed with other columns: the file keeps its own, missing ones are reported
    rows, r = run_logger({"columns": "t1, t5"}, d, ["1,2"], 1)
    check("resumed run keeps its header", rows[0], ["time", "t1", "t2", "t3", "t4", "reply", "local_time"])
    check("resumed row", rows[-1][1:6], ["1.0", "", "", "", "1,2"])
    check("changed columns reported", "t5" in r.last_error, True)

    d2 = tempfile.mkdtemp(prefix="gw-logger-")
    rows, r = run_logger({}, d2, ["+1.07839297E+02"], 1)
    check("single value as before", (rows[0], rows[1][1]),
          (["time", "value", "reply", "local_time"], "107.839297"))

    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
