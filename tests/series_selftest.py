"""Self-test of series.py (a run's numeric columns by time interval), no gateway needed.

    python3 tests/series_selftest.py
"""
import json
import os
import struct
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import series  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def unpack(b):
    n = struct.unpack("<I", b[:4])[0]
    meta = json.loads(b[4:4 + n])
    off = (4 + n + 7) // 8 * 8
    a = np.frombuffer(b[off:], dtype="<f8").reshape(-1, meta["n"]) if meta["n"] else np.zeros((0, 0))
    return meta, a


def main():
    d = tempfile.mkdtemp(prefix="gwseries-")
    p = os.path.join(d, "data.csv")
    with open(p, "w") as f:
        f.write("# Procedure: test\n#\ntime,v,v_raw,i,reply,label\n")
        for k in range(10):
            f.write(f"{1000 + k},{k}.5,+{k}.5E+0,{'' if k == 3 else -k},+X,{'abc' if k % 2 else ''}\n")
    meta, a = unpack(series.series(p, ["v", "i"]))
    check(meta["numeric"] == ["v", "i"], f"numeric columns: {meta['numeric']} (no *_raw, reply or text-only)")
    check(meta["rows"] == 10 and meta["n"] == 10 and meta["k"] == 1, "all 10 rows, full resolution")
    check(a[0][0] == 1000 and a[1][9] == 9.5 and np.isnan(a[2][3]) and a[2][4] == -4, "time, values, empty cell as NaN")
    meta, a = unpack(series.series(p, ["v"], 1002, 1005))
    check(meta["n"] == 4 and list(a[0]) == [1002, 1003, 1004, 1005], "interval: both ends included")
    meta, a = unpack(series.series(p, ["v"], max_rows=3))
    check(meta["k"] == 4 and meta["n"] == 2 and a[1][0] == np.mean([0.5, 1.5, 2.5, 3.5]), f"block means of {meta['k']} when over max")
    meta, a = unpack(series.series(p, ["i"], max_rows=5))
    check(meta["k"] == 2 and a[1][1] == -2, "a block with an empty cell averages the rest")
    with open(p, "a") as f:
        f.write("1010,10.5,+10.5E+0,-10,+X,\n1011,11")          # second line still being written
    meta, a = unpack(series.series(p, ["v"]))
    check(meta["rows"] == 11 and a[1][-1] == 10.5, "rows added later are read; a partial last line waits")
    with open(p, "w") as f:
        f.write("time,v\n5,1\n")
    meta, a = unpack(series.series(p, ["v"]))
    check(meta["rows"] == 1 and a[1][0] == 1, "a rewritten file is read again from the start")
    try:
        series.series(p, ["nope"])
        check(False, "unknown column refused")
    except ValueError:
        check(True, "unknown column refused")
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
