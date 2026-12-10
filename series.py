"""Numeric columns of a run's data.csv for the results view, by time interval.

The page asks for some columns between two times; it gets them as float64
arrays in one binary reply, at full resolution, or averaged over blocks of k
consecutive rows when the interval holds more rows than it asked for (block
means keep the Allan deviation right for averaging times of k samples and up).

Parsed runs are kept in memory (a few of them, least recently used dropped)
and only the rows added since are parsed on the next request, so a growing
multi-day run costs one full parse.

Reply: uint32 little-endian length of a JSON header, the header, zero padding
to a multiple of 8 bytes, then float64 little-endian arrays of n values each:
time, then each asked-for column (NaN where a cell is empty or not a number).
"""
import csv
import json
import math
import os
import struct
import threading
import warnings
from array import array

KEEP_RUNS = 3
DEFAULT_MAX = 300_000
LIMIT_MAX = 2_000_000

_lock = threading.Lock()
_cache = {}             # path -> _Run, most recently used last


def _num(s):
    try:
        v = float(s)
    except ValueError:
        return math.nan
    return v


class _Run:
    def __init__(self, path):
        self.path = path
        self.offset = 0             # bytes parsed so far
        self.columns = None         # all columns of the header
        self.ti = 0                 # time column
        self.cols = []              # (name, index) of the columns that may be numeric
        self.data = {}              # name -> array('d'); "time" is the time column
        self.lock = threading.Lock()

    def update(self):
        size = os.path.getsize(self.path)
        if size < self.offset:                  # rewritten: start over
            self.__init__(self.path)
        if size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            raw = f.read(size - self.offset)
        end = raw.rfind(b"\n") + 1              # complete lines only
        if not end:
            return
        self.offset += end
        lines = raw[:end].decode("utf-8", "replace").splitlines()
        if self.columns is None:
            while lines and (lines[0].startswith("#") or not lines[0].strip()):
                lines.pop(0)
            if not lines:
                return
            self.columns = next(csv.reader([lines.pop(0)]))
            low = [c.strip().lower() for c in self.columns]
            self.ti = next((i for i, c in enumerate(low) if c == "time"), 0)
            self.cols = [(c, i) for i, c in enumerate(self.columns)
                         if i != self.ti and not low[i].endswith("_raw") and low[i] != "reply"]
            self.data = {"time": array("d")}
            for c, _ in self.cols:
                self.data[c] = array("d")
        t, ti, n = self.data["time"], self.ti, len(self.columns)
        outs = [(self.data[c], i) for c, i in self.cols]
        for line in lines:
            if not line or line[0] == "#":
                continue
            cells = next(csv.reader([line])) if '"' in line else line.split(",")
            if len(cells) <= ti:
                continue
            tv = _num(cells[ti])
            if math.isnan(tv):
                continue
            t.append(tv)
            for a, i in outs:
                a.append(_num(cells[i]) if i < len(cells) and cells[i] != "" else math.nan)

    def numeric(self):
        """Columns with at least one number."""
        import numpy as np
        out = []
        for c, _ in self.cols:
            a = np.frombuffer(self.data[c], dtype=np.float64)
            if a.size and not np.isnan(a).all():
                out.append(c)
        return out


def _run(path):
    with _lock:
        r = _cache.pop(path, None) or _Run(path)
        _cache[path] = r
        while len(_cache) > KEEP_RUNS:
            _cache.pop(next(iter(_cache)))
    return r


def series(path, cols=(), t0=None, t1=None, max_rows=DEFAULT_MAX):
    """Binary reply (see the module notes) for these columns between t0 and t1."""
    import numpy as np
    if not os.path.exists(path):
        raise FileNotFoundError("no data yet")
    r = _run(path)
    with r.lock:
        r.update()
        if r.columns is None:
            meta = {"columns": [], "numeric": [], "n": 0, "k": 1, "rows": 0, "first": None, "last": None}
            return _pack(meta, [])
        unknown = [c for c in cols if c not in r.data or c == "time"]
        if unknown:
            raise ValueError(f"no numeric column {unknown[0]!r}")
        t = np.frombuffer(r.data["time"], dtype=np.float64)
        rows = t.size
        first, last = (float(t[0]), float(t[-1])) if rows else (None, None)
        i0 = 0 if t0 is None else int(np.searchsorted(t, t0, "left"))
        i1 = rows if t1 is None else int(np.searchsorted(t, t1, "right"))
        i1 = max(i0, i1)
        arrs = [t[i0:i1].copy()] + [np.frombuffer(r.data[c], dtype=np.float64)[i0:i1].copy() for c in cols]
        numeric = r.numeric()
    n = i1 - i0
    max_rows = max(1, min(LIMIT_MAX, int(max_rows or DEFAULT_MAX)))
    k = 1
    if n > max_rows:
        k = math.ceil(n / max_rows)
        m = n // k * k
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)       # all-NaN blocks stay NaN
            arrs = [np.nanmean(a[:m].reshape(-1, k), axis=1) for a in arrs]
    meta = {"columns": list(cols), "numeric": numeric, "n": int(arrs[0].size), "k": k,
            "rows": rows, "first": first, "last": last, "from_row": i0, "to_row": i1}
    return _pack(meta, arrs)


def _pack(meta, arrs):
    head = json.dumps(meta).encode()
    pre = struct.pack("<I", len(head)) + head
    pre += b"\0" * (-len(pre) % 8)
    return pre + b"".join(a.astype("<f8").tobytes() for a in arrs)
