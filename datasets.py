"""Data files: CSV files from elsewhere, imported so the results view can use
them next to a job's data (a room logger, another lab's readings, ...).

An import is stored as <state>/datasets/<id>/data.csv with a "time" column of
Unix times first, then the file's other columns as they were, and meta.json.
The time column is found by name (time, timestamp, datetime, date, ...; else
the first column), or a date and a time column (date/datum/data, time/zeit/ora)
are combined. Times can be
Unix seconds (or milliseconds), ISO 8601 or day/month/year text; text without
a time zone is taken as the gateway's local time. Separators , ; and tab, and
decimal commas, are recognised.
"""
import csv
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime

MAX_BYTES = 64 << 20
MAX_COLS = 200
DIR = None
LOCK = threading.Lock()
ID_RE = re.compile(r"[0-9a-f]{8}")
TIME_NAMES = ("time", "timestamp", "datetime", "date_time", "date time", "unix", "unix_time", "epoch", "t",
              "zeitstempel", "zeit", "ora", "hora", "heure", "date", "datum", "data", "fecha")
DATE_ONLY = ("date", "datum", "data", "fecha", "day")           # a date column and a time column: combined
TIME_ONLY = ("time", "zeit", "uhrzeit", "ora", "hora", "heure")
FORMATS = ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%Y/%m/%d %H:%M:%S",
           "%m/%d/%Y %I:%M:%S %p", "%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d")
NUM_COMMA = re.compile(r"[-+]?\d+,\d+(?:[eE][-+]?\d+)?")


def init(state_dir):
    global DIR
    DIR = os.path.join(state_dir, "datasets")
    os.makedirs(DIR, exist_ok=True)


def path(did):
    if not ID_RE.fullmatch(did or ""):
        raise ValueError("bad data file id")
    p = os.path.join(DIR, did)
    if not os.path.isdir(p):
        raise FileNotFoundError(did)
    return p


def meta(did):
    with open(os.path.join(path(did), "meta.json")) as f:
        return json.load(f)


def list_all():
    out = []
    for d in sorted(os.listdir(DIR)) if DIR and os.path.isdir(DIR) else []:
        try:
            out.append(meta(d))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda m: -m.get("created", 0))


def delete(did):
    shutil.rmtree(path(did))


def _parse_time(s, fmt_cache):
    s = s.strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        pass
    else:
        if v > 1e11:                    # milliseconds
            v /= 1000
        if v < 1e8:
            raise ValueError(f"time {s!r} isn't a date: give dates and times, or Unix times")
        return v
    if re.match(r"\d{4}[-/]\d", s):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00").replace("/", "-"))
            return d.timestamp()            # naive: local time
        except ValueError:
            pass
    t, frac = s, 0.0
    m = re.match(r"(.*\d)(\.\d+)$", s)      # fractional seconds, which the formats don't cover
    if m and ":" in m.group(1):
        t, frac = m.group(1), float(m.group(2))
    for f in fmt_cache + [f for f in FORMATS if f not in fmt_cache]:
        try:
            d = datetime.strptime(t, f)
        except ValueError:
            continue
        fmt_cache[:] = [f]
        return time.mktime(d.timetuple()) + frac
    raise ValueError(f"can't read the time {s!r}")


def import_csv(name, raw):
    if len(raw) > MAX_BYTES:
        raise ValueError(f"the file is over {MAX_BYTES >> 20} MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if len(lines) < 2:
        raise ValueError("the file has no data rows")
    sample = "\n".join(lines[:50])
    delim = max(",;\t", key=lambda d: (min(ln.count(d) for ln in lines[:20]), sample.count(d)))
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    head = [h.strip() or f"col{i + 1}" for i, h in enumerate(rows[0])]
    if len(head) > MAX_COLS:
        raise ValueError(f"more than {MAX_COLS} columns")
    seen = {}
    for i, h in enumerate(head):                # unique names
        if h in seen:
            seen[h] += 1
            head[i] = f"{h}_{seen[h]}"
        else:
            seen[h] = 1
    low = [h.lower() for h in head]
    tcols = None
    di = next((low.index(n) for n in DATE_ONLY if n in low), None)
    hi = next((low.index(n) for n in TIME_ONLY if n in low), None)
    if di is not None and hi is not None:
        tcols = (di, hi)
    else:
        ti = next((low.index(n) for n in TIME_NAMES if n in low), 0)
        tcols = (ti,)
    comma = delim != "," and any(NUM_COMMA.fullmatch(c.strip()) for r in rows[1:20] for c in r)
    keep = [i for i in range(len(head)) if i not in tcols]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["time"] + [head[i] for i in keep])
    n, first, last, bad, cache = 0, None, None, 0, []
    for r in rows[1:]:
        if len(r) < len(head):
            r = r + [""] * (len(head) - len(r))
        try:
            t = _parse_time(" ".join(r[i] for i in tcols), cache)
        except ValueError as e:
            if n == 0 and bad == 0:
                raise ValueError(f"{e} (column {' + '.join(head[i] for i in tcols)})") from None
            bad += 1
            continue
        if t is None:
            bad += 1
            continue
        vals = [r[i].strip() for i in keep]
        if comma:
            vals = [v.replace(",", ".") if NUM_COMMA.fullmatch(v) else v for v in vals]
        w.writerow([repr(t)] + vals)
        n += 1
        first = t if first is None else min(first, t)
        last = t if last is None else max(last, t)
    if not n:
        raise ValueError("no rows with a time")
    did = secrets.token_hex(4)
    d = os.path.join(DIR, did)
    with LOCK:
        os.makedirs(d)
        with open(os.path.join(d, "data.csv"), "w", newline="") as f:
            f.write(out.getvalue())
        m = {"id": did, "name": (name or "data").strip()[:80], "created": time.time(), "rows": n, "skipped": bad,
             "columns": [head[i] for i in keep], "time_from": " + ".join(head[i] for i in tcols),
             "first": first, "last": last}
        with open(os.path.join(d, "meta.json"), "w") as f:
            json.dump(m, f)
    return m
