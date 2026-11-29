"""Helpers for scripts that run as gateway jobs.

A job script is started by the gateway in its own process (see jobrunner.py).
Import this module to get the job's parameters, a results file the gateway can
plot and serve, and a stop flag that the gateway sets on Stop, at the scheduled
stop time, or when the Pi shuts down:

    import gwjob
    import pyvisa

    dmm = pyvisa.ResourceManager().open_resource(gwjob.resource(gwjob.params["meter"]))
    while not gwjob.should_stop():
        gwjob.record(volts=float(dmm.query(":FETCH?")))
        gwjob.sleep(gwjob.params.get("interval_s", 1))

pymeasure procedures don't need this module: jobrunner.py runs them directly
(should_stop() and emit() work as under pymeasure's own Worker). They can still
use gwjob.resource() and gwjob.resumed.
"""
import csv
import json
import os
import threading
import time

run_dir = os.environ.get("GW_RUN_DIR", os.getcwd())
host = os.environ.get("GW_HOST", "127.0.0.1")
params = json.loads(os.environ.get("GW_PARAMS", "{}") or "{}")
resumed = os.environ.get("GW_RESUMED") == "1"   # continuing a run after a reboot or an error
job_name = os.environ.get("GW_JOB_NAME", "")
data_path = os.path.join(run_dir, "data.csv")


def _run_started():
    try:
        with open(os.path.join(run_dir, "run.json")) as f:
            return float(json.load(f)["started"])
    except (OSError, ValueError, KeyError, TypeError):
        return time.time()


# when this run first started; a resumed run keeps it, so durations count from here
run_started = _run_started()

_stop = threading.Event()


def resource(name):
    """VISA resource string for an instrument on this gateway: an alias (k2000),
    gpib1,22 or asrl0. Strings that are already VISA resources pass through."""
    if "::" in name:
        return name
    return f"TCPIP::{host}::{name}::INSTR"


_GW = []  # the open inst0 link, kept for the whole run


def _gateway(command):
    """Send a command to the gateway itself (inst0) and return its answer. The
    link stays open between calls; after a connection error it is opened again
    and the command sent once more."""
    import pyvisa
    for attempt in (1, 2):
        if not _GW:
            rm = pyvisa.ResourceManager(os.environ.get("PYVISA_LIBRARY", "@py"))
            _GW.append(rm.open_resource(f"TCPIP::{host}::inst0::INSTR", timeout=30000))
        try:
            reply = _GW[0].query(command).strip()
            break
        except pyvisa.errors.VisaIOError as e:
            try:
                _GW.pop().close()
            except Exception:           # noqa: BLE001
                pass
            if attempt == 2 or e.error_code == pyvisa.constants.StatusCode.error_timeout:
                raise
    if reply.startswith("ERROR"):
        raise RuntimeError(f"gateway: {reply}")
    return reply


def trigger_group(names):
    """Trigger several instruments together: a GPIB GET to each listed instrument,
    back to back on each bus (well under a millisecond apart), buses in parallel;
    RS-232 instruments get their trigger command. Then read each instrument.
    Names are aliases or gpibN,addr. The instruments must be set up to take a
    reading on a bus trigger (HP 3456A: T4 hold; Keithley 2000: :TRIG:SOUR BUS)."""
    _gateway("TRIGGER " + ",".join(names))


def go_to_local(names):
    """Return instruments to front panel control (GPIB go to local). A bus name
    (gpib1) returns every instrument on that bus to local."""
    _gateway("LOCAL " + ",".join(names))


def owner(name):
    """The job that has an instrument to itself ("job: name"), or None."""
    o = _gateway(f"OWNER? {name}")
    return None if o == "NONE" else o


def wait_stable(read, targets, tolerance_pct=1.0, count=5, interval=1.0, timeout=0.0,
                tolerance=None):
    """Wait until readings settle before logging.

    read() returns {name: value}; targets is {name: target value} or
    {name: (target value, tolerance in %)}. Waits until every value is within its
    tolerance (tolerance_pct % by default, or the absolute `tolerance` if given) of
    its target for `count` readings in a row. Shows the progress on the
    job page. Returns True when settled, False on stop or after `timeout` seconds
    (0: no limit)."""
    t_end = time.time() + timeout if timeout else None
    ok = 0
    while not should_stop():
        values = read()
        bad = []
        for name, spec in targets.items():
            target, pct = spec if isinstance(spec, (tuple, list)) else (spec, tolerance_pct)
            v = values.get(name)
            tol = tolerance if tolerance is not None else abs(target) * pct / 100
            if not isinstance(v, (int, float)) or abs(v - target) > tol:
                bad.append(f"{name} {v!r} (target {target:g})")
        ok = 0 if bad else ok + 1
        progress(message=f"waiting for stable readings ({ok}/{count})" + (": " + "; ".join(bad) if bad else ""))
        if ok >= count:
            progress(message="stable, logging")
            return True
        if t_end and time.time() >= t_end:
            progress(message="not stable before the time-out")
            return False
        if sleep(interval):
            break
    return False


def should_stop():
    return _stop.is_set()


def request_stop():
    _stop.set()


def sleep(seconds):
    """Sleep, waking early if the job is told to stop. Returns True if it was."""
    return _stop.wait(max(0.0, seconds))


def progress(percent=None, message=None):
    """Show progress (0-100) and/or a status line on the gateway's job page."""
    d = {"t": time.time()}
    if percent is not None:
        d["progress"] = float(percent)
    if message is not None:
        d["message"] = str(message)[:200]
    _write_json(os.path.join(run_dir, "progress.json"), d)


_lock = threading.Lock()
_columns = None


def record(**values):
    """Append one row to the run's data.csv. The first call fixes the columns
    (a resumed run keeps the columns already in the file). Every row gets a
    unix time stamp in the 'time' column unless it brings its own.

    Numbers are stored at full precision; text is kept as it is, so a raw
    instrument reply can go in its own column next to the parsed value:
    record(volts=v, raw="+10.000909E+0")."""
    global _columns
    values.setdefault("time", round(time.time(), 3))
    with _lock:
        if _columns is None:
            _columns = _existing_columns()
            if _columns is None:
                _columns = ["time"] + [k for k in values if k != "time"]
                with open(data_path, "w", newline="") as f:
                    csv.writer(f).writerow(_columns)
        with open(data_path, "a", newline="") as f:
            csv.writer(f).writerow([_cell(values.get(c, "")) for c in _columns])


def _cell(v):
    """CSV text of a value: numbers at full precision (numpy ones too, which
    repr() would write as "np.float64(...)"), text as it is."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (str, bytes)):
        return v.decode("latin-1") if isinstance(v, bytes) else v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if isinstance(v, int) or (hasattr(v, "dtype") and v.dtype.kind in "iu"):
        return int(v)
    return repr(f)


def _existing_columns():
    try:
        with open(data_path, newline="") as f:
            for line in f:
                if line.startswith("#") or not line.strip():
                    continue
                return next(csv.reader([line]))
    except OSError:
        return None
    return None


def _write_json(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)
