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
    unix time stamp in the 'time' column unless it brings its own."""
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
    if isinstance(v, float):
        return repr(v)
    return v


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
