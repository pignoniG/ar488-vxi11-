"""Jobs: measurements the gateway runs by itself, on a schedule, across reboots.

A job is either
  * "logger": a query sent at a fixed interval, recording the first number of
    each reply (runs inside the gateway, no extra software), or
  * "script": a Python script or pymeasure Procedure from the script library,
    run by jobrunner.py in its own process with the jobs virtualenv's python.
    It talks to the instruments over VXI-11 through this gateway (127.0.0.1),
    so it queues with the other clients like any of them.

Every start of a job makes a run: <state>/jobs/<job id>/<run id>/ with
run.json (what happened), data.csv (the results), output.log (the script's
output) and whatever else the script writes there.

Schedule: start now or at a time, optionally repeat every N seconds; stop
when the script ends, after a time limit per run, or at a fixed time. A job
that was running when the gateway stopped (reboot, power cut, service
restart) continues its run when the gateway is back (on_boot = "resume"),
starts a new run ("new") or stays stopped ("stop"). A script that fails is
restarted after retry_delay_s, up to max_retries times in a row (on_error =
"retry"); its run continues, data.csv is appended to.

Pause: the job stops talking to its instruments (they are freed and put back
in local, so the front panel works) but its run stays open; resume continues
the same run, data.csv is appended to. The pause shows as two notes in the run
and does not count towards the time limit. A paused job stays paused across
reboots.
"""
import csv
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time

log = logging.getLogger("webui.jobs")

HERE = os.path.dirname(os.path.abspath(__file__))
BUILTIN_SCRIPTS = os.path.join(HERE, "scripts")
FLOAT_RE = re.compile(rb"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
RESERVED_COLUMNS = {"time", "reply", "local_time"}
SCPI_NAN = 9.9e37               # SCPI not-a-number / overflow (9.91E37, 9.9E37): logged as empty


def parse_columns(spec):
    """Names for the numbers of a logger reply: "t1, t2 t3" -> ["t1", "t2", "t3"];
    empty -> ["value"]. ValueError if a name is bad, reserved or repeated."""
    names = [n for n in re.split(r"[\s,;]+", str(spec or "").strip()) if n]
    if not names:
        return ["value"]
    if len(names) > 32:
        raise ValueError("at most 32 columns")
    for n in names:
        if not COLUMN_RE.match(n) or n.lower() in RESERVED_COLUMNS:
            raise ValueError(f"column name {n!r}: letters, digits and _, not time, reply or local_time")
    if len({n.lower() for n in names}) != len(names):
        raise ValueError("column names must differ")
    return names


def reply_values(txt, n):
    """The first n numbers of a reply, None for missing ones and for SCPI's
    not-a-number/overflow (9.9E37 and up)."""
    out = []
    for m in FLOAT_RE.finditer(txt.encode("latin-1")):
        v = float(m.group(0))
        out.append(None if abs(v) >= SCPI_NAN else v)
        if len(out) == n:
            break
    return out + [None] * (n - len(out))


SCRIPT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,60}\.py$")
STOP_GRACE_S = 15               # SIGTERM -> SIGKILL
TICK_S = 1.0
MAX_SCRIPT = 256 * 1024
LIVE_POINTS = 5000

W = None                        # webui module (make_device, dev_io, unescape, ...)
STATE = None
PYTHON = None                   # interpreter for script jobs
JOBS_DIR = None
USER_SCRIPTS = None
RT = {}                         # job id -> Runtime
LOCK = threading.RLock()
_shutting_down = threading.Event()
_describe_cache = {}            # (path, mtime) -> description


def now():
    return time.time()


def stamp(t=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t or now()))


# ---- persistence -------------------------------------------------------------
def cfgs():
    return STATE.data["jobs"]


def cfg_of(jid):
    for c in cfgs():
        if c["id"] == jid:
            return c
    raise KeyError(jid)


def save():
    STATE.save()


def run_dir(jid, rid):
    return os.path.join(JOBS_DIR, jid, rid)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, path)


def run_info(jid, rid):
    return read_json(os.path.join(run_dir(jid, rid), "run.json"), {})


def update_run(jid, rid, **kv):
    path = os.path.join(run_dir(jid, rid), "run.json")
    d = read_json(path, {})
    d.update(kv)
    write_json(path, d)
    return d


def list_runs(jid):
    base = os.path.join(JOBS_DIR, jid)
    try:
        names = sorted((n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n))), reverse=True)
    except OSError:
        return []
    out = []
    for rid in names:
        d = run_info(jid, rid)
        if not d:
            continue
        p = os.path.join(base, rid, "data.csv")
        d["data_bytes"] = os.path.getsize(p) if os.path.exists(p) else 0
        out.append(d)
    return out


# ---- runners -----------------------------------------------------------------
def _expect_check(spec):
    """A reply check from "len=N" or a regular expression the whole reply must
    match; empty: everything passes."""
    spec = str(spec or "").strip()
    if not spec:
        return lambda s: True
    if spec.startswith("len="):
        n = int(spec[4:])
        return lambda s: len(s) == n
    r = re.compile(spec)
    return lambda s: r.fullmatch(s) is not None


class LoggerRunner(threading.Thread):
    """kind = logger: query at an interval, inside the gateway."""

    def __init__(self, cfg, rdir, resumed):
        super().__init__(daemon=True, name=f"job-{cfg['id']}")
        self.cfg, self.rdir, self.resumed = cfg, rdir, resumed
        self.stop_ev = threading.Event()
        self.result = None
        self.count = 0
        self.errors = 0
        self.last_error = ""
        self.last_reply = ""
        self.started_at = now()
        self.last_at = None
        self.csv_path = os.path.join(rdir, "data.csv")
        self.columns = parse_columns(cfg.get("columns"))
        self._header = None             # the CSV's columns, read from the file if it exists

    def alive(self):
        return self.is_alive()

    def terminate(self):
        self.stop_ev.set()

    def kill(self):
        self.stop_ev.set()

    def run(self):
        c = self.cfg
        status, error = "Finished", None
        try:
            key, dev = W.make_device(c["resource"], f"job: {c['name']}")
        except KeyError:
            self.result = {"status": "Failed", "error": f"unknown instrument {c['resource']}"}
            return
        try:
            tmo = int(float(c.get("timeout_s", 5)) * 1000)
            expect = _expect_check(c.get("expect", ""))

            def send_setup(why=""):
                if not c.get("setup"):
                    return
                if why:
                    self._error(f"{why}: sending the setup again")
                try:
                    W.dev_io(dev, "write", W.unescape(c["setup"]), tmo)
                except W.IOError_ as e:
                    self._error(f"setup: {e}")

            def query():
                """(value, reply text); the setup is sent again, and the query
                repeated once, after an error or a reply that doesn't match."""
                for attempt in (1, 2):
                    try:
                        reply, _ = W.dev_io(dev, "query", W.unescape(c["query"]), tmo)
                    except W.IOError_ as e:
                        problem, txt = str(e), ""
                    else:
                        txt = (reply or b"").decode("latin-1").strip()
                        problem = None if expect(txt) else f"unexpected reply {txt[:40]!r}"
                    if problem is None:
                        return reply_values(txt, len(self.columns)), txt
                    if attempt == 1:
                        send_setup(problem)
                self._error(problem)
                return [None] * len(self.columns), txt

            send_setup()
            interval = max(0.2, float(c.get("interval_s", 1)))
            settle_n = int(c.get("settle_count") or 0)
            if settle_n and c.get("settle_target") not in (None, ""):
                self._settle(query, float(c["settle_target"]), float(c.get("settle_tol_pct") or 1),
                             settle_n, interval)
            nxt = time.monotonic()
            while not self.stop_ev.is_set():
                t = now()
                vals, txt = query()
                self.count += 1
                self.last_at = t
                self.last_reply = txt[:80]
                self._append(t, vals, txt)
                nxt += interval
                delay = nxt - time.monotonic()
                if delay < 0:                   # fell behind (slow instrument): don't burst
                    nxt = time.monotonic()
                    delay = 0
                self.stop_ev.wait(delay)
            status = "Aborted"
        except Exception as e:                  # noqa: BLE001
            log.exception("job %s", c["name"])
            status, error = "Failed", str(e)
        finally:
            dev.device_close()
            self.result = {"status": status, "error": error, "signal": None}

    def _settle(self, query, target, tol_pct, count, interval):
        """Wait until `count` readings in a row are within tol_pct % of target."""
        ok, tol = 0, abs(target) * tol_pct / 100
        prog = os.path.join(os.path.dirname(self.csv_path), "progress.json")
        while not self.stop_ev.is_set():
            vals, _ = query()
            v = vals[0]
            ok = ok + 1 if v is not None and abs(v - target) <= tol else 0
            write_json(prog, {"t": now(), "message": f"waiting for stable readings ({ok}/{count}), last {v}"})
            if ok >= count:
                write_json(prog, {"t": now(), "message": "stable, logging"})
                return
            self.stop_ev.wait(interval)

    def _error(self, msg):
        self.errors += 1
        self.last_error = f"{time.strftime('%H:%M:%S')} {msg}"

    def _csv_header(self):
        """The columns of this run's CSV: the file's own when it exists (a resumed
        run keeps its columns even if the job's were changed), else new ones."""
        if self._header is None:
            try:
                with open(self.csv_path, newline="") as f:
                    self._header = next(csv.reader(f), None)
            except OSError:
                pass
            if self._header:
                lost = [n for n in self.columns if n not in self._header]
                if lost:
                    self._error(f"columns {', '.join(lost)} aren't in this run's file; "
                                "changed columns apply from the next run")
        return self._header

    def _append(self, t, vals, txt):
        cells = {n: "" if v is None else repr(v) for n, v in zip(self.columns, vals)}
        cells.update(time=f"{t:.3f}", reply=txt[:200],
                     local_time=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int(t % 1 * 1000):03d}")
        try:
            header = self._csv_header()
            with open(self.csv_path, "a", newline="") as f:
                w = csv.writer(f)
                if not header:
                    header = self._header = ["time", *self.columns, "reply", "local_time"]
                    w.writerow(header)
                w.writerow([cells.get(n, "") for n in header])
        except OSError as e:
            self._error(f"CSV: {e}")


class ScriptRunner:
    """kind = script: jobrunner.py in its own process group."""

    def __init__(self, cfg, rdir, resumed):
        self.cfg, self.rdir, self.resumed = cfg, rdir, resumed
        self.proc = None
        self.result = None

    def start(self):
        path = script_path(self.cfg["script"])
        write_json(os.path.join(self.rdir, "spec.json"),
                   {"script": path, "params": self.cfg.get("params", {}),
                    "procedure": self.cfg.get("procedure")})
        try:
            os.remove(os.path.join(self.rdir, "result.json"))
        except OSError:
            pass
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NOTIFY_", "INVOCATION_", "WATCHDOG_"))}
        env.update(GW_RUN_DIR=self.rdir, GW_HOST="127.0.0.1", GW_JOB_NAME=self.cfg["name"],
                   GW_PARAMS=json.dumps(self.cfg.get("params", {})), GW_RESUMED="1" if self.resumed else "0",
                   PYVISA_LIBRARY="@py", PYTHONUNBUFFERED="1", HOME=os.path.join(JOBS_DIR, ".home"),
                   MPLCONFIGDIR=os.path.join(JOBS_DIR, ".home", ".cache"))
        out = open(os.path.join(self.rdir, "output.log"), "ab")
        try:
            self.proc = subprocess.Popen([PYTHON, os.path.join(HERE, "jobrunner.py"), "run", self.rdir],
                                         cwd=self.rdir, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                         stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            out.close()

    def alive(self):
        if self.proc is None or self.proc.poll() is not None:
            if self.proc is not None and self.result is None:
                r = read_json(os.path.join(self.rdir, "result.json"))
                code = self.proc.returncode
                if r is None:                   # killed before it could say
                    r = {"status": "Failed" if code not in (0, -signal.SIGTERM, -signal.SIGKILL) else "Aborted",
                         "error": f"exit code {code}" if code else None,
                         "signal": -code if code and code < 0 else None}
                r["exit_code"] = code
                self.result = r
            return False
        return True

    def terminate(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def kill(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @property
    def pid(self):
        return self.proc.pid if self.proc else None


class Runtime:
    """What the manager knows about a job beyond its stored config."""

    def __init__(self):
        self.runner = None
        self.stop_reason = None         # set when the manager stops the run: user, time limit, stop time
        self.stop_sent = 0
        self.retry_at = None
        self.retries = 0
        self.segment_start = 0


# ---- scripts -----------------------------------------------------------------
def script_path(ref):
    where, _, name = str(ref).partition("/")
    if not SCRIPT_RE.match(name) or where not in ("builtin", "user"):
        raise ValueError(f"bad script name {ref!r}")
    return os.path.join(BUILTIN_SCRIPTS if where == "builtin" else USER_SCRIPTS, name)


def list_scripts():
    out = []
    for where, base in (("builtin", BUILTIN_SCRIPTS), ("user", USER_SCRIPTS)):
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for n in names:
            if SCRIPT_RE.match(n):
                p = os.path.join(base, n)
                out.append({"ref": f"{where}/{n}", "name": n, "builtin": where == "builtin",
                            "bytes": os.path.getsize(p), "mtime": os.path.getmtime(p)})
    return out


def read_script(ref):
    with open(script_path(ref)) as f:
        return f.read()


def save_script(name, source):
    if not SCRIPT_RE.match(name):
        raise ValueError("script names are letters, digits, _ - . and end in .py")
    if len(source.encode()) > MAX_SCRIPT:
        raise ValueError("script too large")
    try:
        compile(source, name, "exec")
    except SyntaxError as e:
        raise ValueError(f"syntax error, line {e.lineno}: {e.msg}")
    os.makedirs(USER_SCRIPTS, exist_ok=True)
    path = os.path.join(USER_SCRIPTS, name)
    with open(path + ".tmp", "w") as f:
        f.write(source)
    os.replace(path + ".tmp", path)
    return f"user/{name}"


def delete_script(ref):
    if not ref.startswith("user/"):
        raise ValueError("built-in scripts can't be deleted")
    used = [c["name"] for c in cfgs() if c.get("script") == ref]
    if used:
        raise ValueError(f"used by job {', '.join(used)}")
    os.remove(script_path(ref))


def describe(ref):
    path = script_path(ref)
    key = (path, os.path.getmtime(path))
    if key in _describe_cache:
        return _describe_cache[key]
    if not PYTHON:
        return {"error": "no python with pymeasure for jobs (see [jobs] python in the config)"}
    try:
        r = subprocess.run([PYTHON, os.path.join(HERE, "jobrunner.py"), "describe", path],
                           capture_output=True, text=True, timeout=60,
                           env={**os.environ, "HOME": os.path.join(JOBS_DIR, ".home"),
                                "MPLCONFIGDIR": os.path.join(JOBS_DIR, ".home", ".cache")})
        d = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else \
            {"error": (r.stderr.strip().splitlines() or ["no output"])[-1]}
    except (subprocess.TimeoutExpired, ValueError) as e:
        d = {"error": str(e)}
    if "error" not in d:
        _describe_cache[key] = d
    return d


# ---- job definitions -----------------------------------------------------------
ON_BOOT = ("resume", "new", "stop")
ON_ERROR = ("retry", "stop")


def _num(body, key, default, lo, hi, what):
    v = body.get(key, default)
    try:
        v = float(v if v not in ("", None) else default)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: not a number")
    if not lo <= v <= hi:
        raise ValueError(f"{what} must be {lo:g} to {hi:g}")
    return v


def save_job(body):
    name = str(body.get("name", "")).strip()[:60]
    if not name:
        raise ValueError("Give the job a name")
    kind = body.get("kind", "logger")
    jid = str(body.get("id") or "") or secrets.token_hex(4)
    if not re.fullmatch(r"[0-9a-f]{8}", jid):
        raise ValueError("bad job id")
    old = next((c for c in cfgs() if c["id"] == jid), None)
    c = {"id": jid, "name": name, "kind": kind}
    if kind == "logger":
        key = W.registry().resolve(str(body.get("resource", "")))
        if key == "inst0":
            raise ValueError("pick an instrument")
        query = str(body.get("query", "")).strip()
        if not query:
            raise ValueError("Enter the query to send, e.g. :FETCH?")
        expect = str(body.get("expect", "")).strip()
        try:
            _expect_check(expect)
        except (re.error, ValueError) as e:
            raise ValueError(f"expected reply: {e}")
        target = body.get("settle_target")
        c.update(resource=str(body["resource"]).strip(), setup=str(body.get("setup", "")), query=query,
                 interval_s=_num(body, "interval_s", 1, 0.2, 86400, "interval"),
                 timeout_s=_num(body, "timeout_s", 5, 0.1, 120, "timeout"),
                 expect=expect,
                 settle_target=None if target in (None, "") else _num(body, "settle_target", 0, -1e30, 1e30,
                                                                       "stable target"),
                 settle_tol_pct=_num(body, "settle_tol_pct", 1, 0, 100, "stable tolerance"),
                 settle_count=int(_num(body, "settle_count", 0, 0, 10000, "stable readings")),
                 columns=", ".join(parse_columns(body.get("columns"))) if str(body.get("columns") or "").strip()
                 else "")
    elif kind == "script":
        ref = str(body.get("script", ""))
        if not os.path.exists(script_path(ref)):
            raise ValueError("pick a script")
        params = body.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        c.update(script=ref, params=params)
        if body.get("procedure"):
            c["procedure"] = str(body["procedure"])
    else:
        raise ValueError("kind must be logger or script")
    start_at = body.get("start_at") or 0
    stop_at = body.get("stop_at") or 0
    c.update(start_at=float(start_at), stop_at=float(stop_at),
             repeat_s=_num(body, "repeat_s", 0, 0, 365 * 86400, "repeat interval"),
             stop_after_s=_num(body, "stop_after_s", 0, 0, 365 * 86400, "time limit"),
             retry_delay_s=_num(body, "retry_delay_s", 30, 1, 86400, "retry delay"),
             max_retries=int(_num(body, "max_retries", 10, 0, 100000, "retries")),
             on_boot=body.get("on_boot", "resume"), on_error=body.get("on_error", "retry"),
             exclusive=bool(body.get("exclusive", True)), local_at_end=bool(body.get("local_at_end", False)),
             notes=str(body.get("notes", ""))[:2000])
    if c["on_boot"] not in ON_BOOT or c["on_error"] not in ON_ERROR:
        raise ValueError("bad on_boot / on_error")
    if c["stop_at"] and c["start_at"] and c["stop_at"] <= c["start_at"]:
        raise ValueError("the stop time is before the start time")
    if 0 < c["repeat_s"] < 1:
        raise ValueError("repeat interval must be at least 1 s")
    with LOCK:
        # runtime fields survive an edit
        for k in ("active", "run", "next_start", "anchor", "created", "paused"):
            if old and k in old:
                c[k] = old[k]
        c.setdefault("created", now())
        c.setdefault("active", False)
        if old:
            cfgs()[cfgs().index(old)] = c
        else:
            cfgs().append(c)
        if c["active"] and not running(jid) and not c.get("paused"):
            c["next_start"] = _first_start(c)
        save()
    return jid


def _first_start(c):
    """Start time, or now if it has passed (or there is none)."""
    return max(c.get("start_at") or 0, now())


def _next_slot(c, after):
    r = c.get("repeat_s") or 0
    if not r:
        return None
    anchor = c.get("start_at") or c.get("anchor") or after
    k = int((after - anchor) // r) + 1
    return anchor + k * r


def running(jid):
    rt = RT.get(jid)
    return bool(rt and rt.runner and rt.runner.alive())


def activate(jid):
    if cfg_of(jid).get("paused"):
        return resume(jid)
    with LOCK:
        c = cfg_of(jid)
        if c.get("stop_at") and c["stop_at"] <= now():
            raise ValueError("its stop time has passed; edit the job first")
        c["active"] = True
        c["next_start"] = _first_start(c)
        c["anchor"] = c["next_start"]
        RT.setdefault(jid, Runtime()).retries = 0
        save()
    tick()


def deactivate(jid, reason="stopped by user"):
    with LOCK:
        c = cfg_of(jid)
        c["active"] = False
        c["next_start"] = None
        was_paused = c.pop("paused", None)
        rt = RT.get(jid)
        if rt:
            rt.retry_at = None
        save()
        if rt and rt.runner and rt.runner.alive():
            _stop_run(jid, rt, reason)
        elif c.get("run"):
            r = run_info(jid, c["run"])
            if r.get("status") in ("running", "retrying", "paused"):
                if was_paused:
                    _pause_ended(jid, c["run"], "stopped")
                update_run(jid, c["run"], status="stopped", ended=now(), reason=reason)


def pause(jid, who=""):
    """Stop talking to the instruments but keep the run open (resume continues it)."""
    with LOCK:
        c = cfg_of(jid)
        rt = RT.setdefault(jid, Runtime())
        if c.get("paused"):
            return
        live = rt.runner is not None and rt.runner.alive()
        if not (c.get("active") and c.get("run") and (live or rt.retry_at)):
            raise ValueError("the job isn't running")
        if rt.stop_reason:
            raise ValueError("the job is already stopping")
        c["paused"] = now()
        rid = c["run"]
        add_note(jid, rid, "paused" + (f" ({who})" if who else ""), c["paused"])
        if live:
            _stop_run(jid, rt, "paused")        # _finish() marks the run paused
        else:
            rt.retry_at = None
            update_run(jid, rid, status="paused", reason="paused")
        save()
    log.info("job %s: paused", c["name"])


def resume(jid, who=""):
    with LOCK:
        c = cfg_of(jid)
        rt = RT.setdefault(jid, Runtime())
        if not c.get("paused"):
            raise ValueError("the job isn't paused")
        if rt.runner is not None:
            raise ValueError("the job is still stopping; try again in a few seconds")
        c.pop("paused")
        _pause_ended(jid, c["run"], "resumed" + (f" ({who})" if who else ""))
        rt.retries = 0
        _launch(jid, c, c["run"], True, "resumed after pause")
        save()


def _pause_ended(jid, rid, text):
    """Close the open pause of a run: a note, and the time added to paused_s."""
    info = run_info(jid, rid)
    lst = notes(jid, rid)
    start = next((n["t"] for n in reversed(lst) if n["text"].startswith("paused")), None)
    t = now()
    add_note(jid, rid, text, t)
    if start:
        update_run(jid, rid, paused_s=info.get("paused_s", 0) + max(0, t - start))


def delete_job(jid):
    deactivate(jid, "job deleted")
    rt = RT.get(jid)
    deadline = now() + STOP_GRACE_S + 2
    while rt and rt.runner and rt.runner.alive() and now() < deadline:
        time.sleep(0.2)
    if rt and rt.runner and rt.runner.alive():
        rt.runner.kill()
    with LOCK:
        STATE.data["jobs"] = [c for c in cfgs() if c["id"] != jid]
        RT.pop(jid, None)
        save()
    shutil.rmtree(os.path.join(JOBS_DIR, jid), ignore_errors=True)


def delete_run(jid, rid):
    c = cfg_of(jid)
    if c.get("run") == rid and (running(jid) or c.get("paused")):
        raise ValueError("this run is still going; stop the job first")
    if not re.fullmatch(r"[\w-]+", rid):
        raise ValueError("bad run id")
    shutil.rmtree(run_dir(jid, rid), ignore_errors=True)
    with LOCK:
        if c.get("run") == rid:
            c["run"] = None
            save()


# ---- the manager -------------------------------------------------------------
def _new_run(jid, c):
    rid = time.strftime("%Y%m%d-%H%M%S")
    base = os.path.join(JOBS_DIR, jid)
    while os.path.exists(os.path.join(base, rid)):
        rid = rid.split(".")[0] + "." + secrets.token_hex(2)
    rdir = os.path.join(base, rid)
    os.makedirs(rdir)
    d = {"id": rid, "job": jid, "name": c["name"], "kind": c["kind"], "started": now(), "ended": None,
         "status": "running", "reason": "", "resumes": [], "retries": 0,
         "config": {k: v for k, v in c.items() if k not in ("active", "run", "next_start", "anchor")}}
    write_json(os.path.join(rdir, "run.json"), d)
    return rid


def _launch(jid, c, rid, resumed, note=""):
    rt = RT.setdefault(jid, Runtime())
    rdir = run_dir(jid, rid)
    if c["kind"] == "script" and not PYTHON:
        update_run(jid, rid, status="failed", ended=now(), reason="no python for script jobs")
        c["active"] = False
        return
    r = LoggerRunner(c, rdir, resumed) if c["kind"] == "logger" else ScriptRunner(c, rdir, resumed)
    rt.runner, rt.stop_reason, rt.stop_sent, rt.segment_start = r, None, 0, now()
    rt.retry_at = None
    c["run"] = rid
    if resumed:
        info = run_info(jid, rid)
        update_run(jid, rid, status="running", reason="", resumes=info.get("resumes", []) + [{"t": now(), "why": note}])
    r.start()
    log.info("job %s: %s run %s%s", c["name"], "resumed" if resumed else "started", rid,
             f" ({note})" if note else "")


def _stop_run(jid, rt, reason):
    if rt.stop_reason is None:
        rt.stop_reason = reason
        rt.stop_sent = now()
        rt.runner.terminate()


def _label(c):
    return f"job: {c['name']}"


def _exclusive_for_label(label):
    """Gateway hook: does the job with this label keep its instruments to itself?"""
    c = next((c for c in cfgs() if _label(c) == label), None)
    return bool(c.get("exclusive", True)) if c else True


def _release_instruments(c, run_over, force_local=False):
    """Free the job's instruments; at the real end of a run, optionally return them
    to front panel control."""
    release = getattr(W.GW, "release_owner", None)      # absent in the self-test's stub
    used = release(_label(c)) if release else []
    if run_over and (force_local or c.get("local_at_end")) and used:
        for key in used:
            try:
                W.GW.go_to_local(key)
            except Exception as e:                  # noqa: BLE001
                log.warning("job %s: go to local %s: %s", c["name"], key, e)
        log.info("job %s: %s back to local", c["name"], ", ".join(used))


def _finish(jid, c, rt):
    """The runner has ended: decide what the run's outcome is and what comes next."""
    res = rt.runner.result or {}
    rid = c.get("run")
    rt.runner = None
    t = now()
    st = res.get("status", "Failed")
    err = res.get("error")
    if _shutting_down.is_set():
        return                                      # leave run.json as "running": resumed at boot
    retrying = not rt.stop_reason and (
        (res.get("signal") and st != "Failed")
        or (st == "Failed" and c.get("on_error") == "retry" and rt.retries < c.get("max_retries", 10)))
    if rt.stop_reason == "paused":
        _release_instruments(c, True, force_local=True)
        update_run(jid, rid, status="paused", reason="paused")
        log.info("job %s: run %s paused", c["name"], rid)
        save()
        return
    _release_instruments(c, not retrying)
    if rt.stop_reason:
        reason = rt.stop_reason
        status = "finished" if reason in ("time limit", "stop time") else "stopped"
        if st == "Failed" and err:
            reason += f"; {err}"
        update_run(jid, rid, status=status, ended=t, reason=reason)
        log.info("job %s: run %s %s (%s)", c["name"], rid, status, reason)
        if reason == "time limit" and c.get("active") and c.get("repeat_s"):
            c["next_start"] = _next_slot(c, t)
        elif reason != "time limit" or not c.get("repeat_s"):
            c["active"] = False
            c["next_start"] = None
        save()
        return
    if res.get("signal") and st != "Failed":
        # killed from outside (systemctl stop, OOM, kill): treat like a reboot
        _retry(jid, c, rt, rid, "the process was killed", delay=5)
        return
    if st == "Failed":
        if c.get("on_error") == "retry" and rt.retries < c.get("max_retries", 10):
            _retry(jid, c, rt, rid, err or "error")
            return
        update_run(jid, rid, status="failed", ended=t, reason=err or "error")
        log.warning("job %s: run %s failed: %s", c["name"], rid, err)
    else:
        update_run(jid, rid, status="finished", ended=t, reason="script ended")
        log.info("job %s: run %s finished", c["name"], rid)
    rt.retries = 0
    nxt = _next_slot(c, t) if c.get("active") else None
    if nxt and not (c.get("stop_at") and nxt >= c["stop_at"]):
        c["next_start"] = nxt
    else:
        c["active"] = False
        c["next_start"] = None
    save()


def _retry(jid, c, rt, rid, why, delay=None):
    if now() - rt.segment_start > 600:          # it ran fine for a while: a fresh error streak
        rt.retries = 0
    rt.retries += 1
    rt.retry_at = now() + (delay if delay is not None else c.get("retry_delay_s", 30))
    info = run_info(jid, rid)
    update_run(jid, rid, status="retrying", reason=f"{why}; retry {rt.retries} at {stamp(rt.retry_at)}",
               retries=info.get("retries", 0) + 1)
    log.warning("job %s: %s; retrying at %s", c["name"], why, stamp(rt.retry_at))
    save()


def tick():
    with LOCK:
        t = now()
        for c in list(cfgs()):
            jid = c["id"]
            rt = RT.setdefault(jid, Runtime())
            try:
                _tick_job(jid, c, rt, t)
            except Exception:                   # noqa: BLE001
                log.exception("job %s", c.get("name"))


def _tick_job(jid, c, rt, t):
    if rt.runner is not None:
        if rt.runner.alive():
            if rt.stop_reason:
                if t - rt.stop_sent > STOP_GRACE_S:
                    rt.runner.kill()
            elif not c.get("active"):
                _stop_run(jid, rt, "stopped by user")
            elif c.get("stop_at") and t >= c["stop_at"]:
                _stop_run(jid, rt, "stop time")
            elif c.get("stop_after_s"):
                info = run_info(jid, c["run"])
                if t - info.get("started", t) - info.get("paused_s", 0) >= c["stop_after_s"]:
                    _stop_run(jid, rt, "time limit")
            return
        _finish(jid, c, rt)
        return
    if not c.get("active"):
        return
    if c.get("stop_at") and t >= c["stop_at"]:
        if c.get("run") and run_info(jid, c["run"]).get("status") in ("running", "retrying", "paused"):
            if c.pop("paused", None):
                _pause_ended(jid, c["run"], "stop time")
            update_run(jid, c["run"], status="finished", ended=t, reason="stop time")
        c["active"] = False
        c["next_start"] = None
        save()
        return
    if c.get("paused"):
        return
    if rt.retry_at:
        if t >= rt.retry_at:
            _launch(jid, c, c["run"], True, f"retry {rt.retries}")
            save()
        return
    if c.get("next_start") and t >= c["next_start"]:
        rid = _new_run(jid, c)
        c["next_start"] = None
        _launch(jid, c, rid, False)
        save()


def _resume_at_boot():
    """Jobs that were running when the gateway stopped."""
    for c in cfgs():
        jid = c["id"]
        if not c.get("active"):
            continue
        rid = c.get("run")
        info = run_info(jid, rid) if rid else {}
        if c.get("paused") and info.get("status") == "running":
            update_run(jid, rid, status="paused", reason="paused")   # stopped mid-pause
            continue
        if info.get("status") not in ("running", "retrying"):
            continue                            # armed and waiting: tick() handles next_start
        if c.get("stop_at") and now() >= c["stop_at"]:
            update_run(jid, rid, status="finished", ended=now(), reason="stop time passed while down")
            c["active"] = False
            continue
        pol = c.get("on_boot", "resume")
        if pol == "resume":
            _launch(jid, c, rid, True, "gateway restarted")
        else:
            update_run(jid, rid, status="interrupted", ended=info.get("last_seen") or now(),
                       reason="gateway stopped")
            if pol == "new":
                c["next_start"] = now()
            else:
                c["active"] = False
    save()


def _heartbeat():
    """Note in run.json that the run was alive, so an interrupted run shows when it really ended."""
    for c in cfgs():
        if running(c["id"]) and c.get("run"):
            try:
                update_run(c["id"], c["run"], last_seen=now())
            except OSError:
                pass


def _loop():
    n = 0
    while not _shutting_down.is_set():
        tick()
        n += 1
        if n % 30 == 0:
            with LOCK:
                _heartbeat()
        _shutting_down.wait(TICK_S)


def shutdown():
    """Gateway is stopping: stop the jobs but keep them active, so they resume."""
    _shutting_down.set()
    with LOCK:
        live = [rt.runner for rt in RT.values() if rt.runner and rt.runner.alive()]
        for r in live:
            r.terminate()
    deadline = now() + 8
    for r in live:
        while r.alive() and now() < deadline:
            time.sleep(0.1)
        if r.alive():
            r.kill()
    with LOCK:
        _heartbeat_all_ended()


def _heartbeat_all_ended():
    for c in cfgs():
        rid = c.get("run")
        if c.get("active") and rid and run_info(c["id"], rid).get("status") == "running":
            update_run(c["id"], rid, last_seen=now())


# ---- status and data -----------------------------------------------------------
def job_status(c):
    jid = c["id"]
    rt = RT.get(jid)
    r = rt.runner if rt else None
    # a runner stays until _finish() has recorded how its run ended
    d = {**c, "running": r is not None, "retry_at": rt.retry_at if rt else None,
         "retries": rt.retries if rt else 0, "stopping": bool(rt and rt.stop_reason and r and r.alive()),
         "pausing": bool(rt and rt.stop_reason == "paused" and r and r.alive())}
    if c.get("run"):
        info = run_info(jid, c["run"])
        d["run_info"] = {k: info.get(k) for k in ("id", "started", "ended", "status", "reason", "resumes", "retries", "paused_s")}
        p = os.path.join(run_dir(jid, c["run"]), "data.csv")
        d["data_bytes"] = os.path.getsize(p) if os.path.exists(p) else 0
        prog = read_json(os.path.join(run_dir(jid, c["run"]), "progress.json"))
        if prog:
            d["progress"] = prog
    if isinstance(r, LoggerRunner):
        d.update(count=r.count, errors=r.errors, last_error=r.last_error, last_reply=r.last_reply)
    if isinstance(r, ScriptRunner):
        d["pid"] = r.pid
    return d


def status():
    with LOCK:
        return {"jobs": [job_status(c) for c in cfgs()], "python": PYTHON,
                "pymeasure": _pymeasure_version()}


_pmv = {}


def _pymeasure_version():
    if PYTHON and "v" not in _pmv:
        try:
            r = subprocess.run([PYTHON, "-c", "import pymeasure;print(pymeasure.__version__)"],
                               capture_output=True, text=True, timeout=60)
            _pmv["v"] = r.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            _pmv["v"] = None
    return _pmv.get("v")


def _cell(s):
    """A CSV cell for the API: a number, the text if it isn't one, None if empty."""
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return s


def read_data(jid, rid, offset=0, tail=20000):
    """New rows of a run's data.csv from byte offset on (comment lines skipped).
    offset 0 returns the header and the last `tail` rows. Numbers as numbers,
    text as strings, empty cells null; columns named *_raw or reply stay text.
    Returns {columns, rows, offset, size}."""
    path = os.path.join(run_dir(jid, rid), "data.csv")
    if not os.path.exists(path):
        return {"columns": [], "rows": [], "offset": 0, "size": 0}
    size = os.path.getsize(path)
    columns = []
    with open(path, "rb") as f:
        hdr_end = 0
        for line in f:
            hdr_end += len(line)
            s = line.decode("utf-8", "replace")
            if s.startswith("#") or not s.strip():
                continue
            columns = next(csv.reader([s]))
            break
        start = max(offset, hdr_end)
        if offset == 0 and size - hdr_end > 8 << 20:        # big file: last few MB only
            start = size - (8 << 20)
        f.seek(start)
        raw = f.read()
    end = raw.rfind(b"\n") + 1                  # complete lines only
    text = raw[:end].decode("utf-8", "replace")
    lines = text.splitlines()
    if offset == 0 and start != hdr_end and lines:
        lines = lines[1:]                       # first line may be cut
    rows = []
    text_cols = {i for i, c in enumerate(columns) if c.lower().endswith("_raw") or c.lower() == "reply"}
    for r in csv.reader(l for l in lines if l and not l.startswith("#")):
        rows.append([(x or None) if i in text_cols else _cell(x) for i, x in enumerate(r)])
    if offset == 0:
        rows = rows[-tail:]
    return {"columns": columns, "rows": rows, "offset": start + end, "size": size}


def _time_index(columns):
    """Index of the time stamp column ('time' or 'Time'), or 0."""
    return next((i for i, c in enumerate(columns) if c.strip().lower() == "time"), 0)


def data_csv(jid, rid, since=None):
    """data.csv as plain CSV (header and rows, no # comment lines), only rows with
    a time stamp >= since (unix seconds) if given."""
    path = os.path.join(run_dir(jid, rid), "data.csv")
    out, columns, ti = [], None, 0
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            if columns is None:
                columns = next(csv.reader([line]))
                ti = _time_index(columns)
                out.append(line if line.endswith("\n") else line + "\n")
                continue
            if not line.endswith("\n"):
                break                           # being written
            if since is not None:
                try:
                    if float(next(csv.reader([line]))[ti]) < since:
                        continue
                except (ValueError, IndexError):
                    continue
            out.append(line)
    return "".join(out).encode("utf-8")


def latest(jid):
    """The latest values of a job's current (or last) run: the last row, and per
    column the last non-empty value with its time stamp."""
    c = cfg_of(jid)
    rid = c.get("run") or next(iter(list_runs(jid)), {}).get("id")
    if not rid:
        return {"job": jid, "run": None, "columns": [], "row": None, "last": {}}
    d = read_data(jid, rid, 0, 2000)
    cols, rows = d["columns"], d["rows"]
    ti = _time_index(cols) if cols else 0
    last = {}
    for r in reversed(rows):
        for i, col in enumerate(cols):
            if col not in last and i < len(r) and r[i] is not None and i != ti:
                last[col] = {"time": r[ti] if ti < len(r) else None, "value": r[i]}
        if len(last) >= len(cols) - 1:
            break
    row = dict(zip(cols, rows[-1])) if rows else None
    info = run_info(jid, rid)
    return {"job": jid, "name": c["name"], "run": rid, "status": info.get("status"),
            "running": running(jid), "columns": cols,
            "time": row.get(cols[ti]) if row and cols else None, "row": row, "last": last}


def notes(jid, rid):
    """Notes added to a run: [{"t", "text"}] in time order."""
    return read_json(os.path.join(run_dir(jid, rid), "notes.json"), [])


def add_note(jid, rid, text, t=None, who=""):
    text = str(text).strip()[:500]
    if not text:
        raise ValueError("empty note")
    t = now() if t in (None, "") else float(t)
    with LOCK:
        lst = notes(jid, rid)
        lst.append({"t": t, "text": text, **({"by": who} if who else {})})
        lst.sort(key=lambda n: n["t"])
        write_json(os.path.join(run_dir(jid, rid), "notes.json"), lst)
    return lst


def run_files(jid, rid):
    base = run_dir(jid, rid)
    out = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in sorted(files):
            if n.endswith(".tmp") or n == "spec.json":
                continue
            p = os.path.join(root, n)
            out.append({"name": os.path.relpath(p, base), "bytes": os.path.getsize(p)})
    return out


def file_path(jid, rid, name):
    base = os.path.realpath(run_dir(jid, rid))
    p = os.path.realpath(os.path.join(base, name))
    if not p.startswith(base + os.sep) or not os.path.isfile(p):
        raise KeyError(name)
    return p


def log_tail(jid, rid, n=65536):
    p = os.path.join(run_dir(jid, rid), "output.log")
    try:
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


# ---- labels for the VXI-11 connections of script jobs --------------------------
def label_for_port(port):
    """The job whose process owns the local TCP port (a connection to the gateway
    from 127.0.0.1), or None."""
    # Every established socket on 127.0.0.1 with that local port. Closed ones
    # (TIME_WAIT, inode 0: the portmapper call before each connection, earlier
    # links) may share the port and come first, so all lines are scanned.
    inodes = set()
    for path, ips in (("/proc/net/tcp", ("0100007F",)),
                      ("/proc/net/tcp6", ("0000000000000000FFFF00000100007F",
                                          "00000000000000000000000001000000"))):
        try:
            with open(path) as f:
                next(f)
                for line in f:
                    p = line.split()
                    ip, _, prt = p[1].partition(":")
                    if ip in ips and int(prt, 16) == port and p[3] == "01" and p[9] != "0":
                        inodes.add(p[9])
        except (OSError, ValueError, IndexError, StopIteration):
            pass
    if not inodes:
        return None
    targets = {f"socket:[{i}]" for i in inodes}
    with LOCK:
        procs = [(cfg_of(j)["name"], rt.runner.pid) for j, rt in RT.items()
                 if isinstance(rt.runner, ScriptRunner) and rt.runner.pid]
    for name, pid in procs:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(f"/proc/{pid}/fd/{fd}") in targets:
                        return f"job: {name}"
                except OSError:
                    pass
        except OSError:
            pass
    return None


# ---- start ---------------------------------------------------------------------
def _migrate_loggers():
    """Logger jobs of the earlier Logger page become jobs; their CSV becomes a run."""
    old = STATE.data.get("logger") or []
    if not old:
        return
    for j in old:
        c = {"id": j["id"] if re.fullmatch(r"[0-9a-f]{8}", j["id"]) else secrets.token_hex(4),
             "name": j["name"], "kind": "logger", "resource": j["resource"], "setup": j.get("setup", ""),
             "query": j["query"], "interval_s": j.get("interval_s", 1), "timeout_s": j.get("timeout_s", 5),
             "start_at": 0, "stop_at": 0, "repeat_s": 0, "stop_after_s": 0, "retry_delay_s": 30,
             "max_retries": 10, "on_boot": "resume", "on_error": "retry", "notes": "",
             "created": now(), "active": bool(j.get("enabled")), "next_start": now() if j.get("enabled") else None}
        src = os.path.join(STATE.dir, "logs", f"{j['id']}.csv")
        if os.path.exists(src):
            rid = time.strftime("%Y%m%d-%H%M%S", time.localtime(os.path.getmtime(src)))
            rdir = run_dir(c["id"], rid)
            os.makedirs(rdir, exist_ok=True)
            with open(src, newline="") as fi, open(os.path.join(rdir, "data.csv"), "w", newline="") as fo:
                w = csv.writer(fo)
                w.writerow(["time", "value", "reply", "local_time"])
                for r in list(csv.reader(fi))[1:]:
                    if len(r) >= 3:
                        w.writerow([r[1], r[2], r[3] if len(r) > 3 else "", r[0]])
            write_json(os.path.join(rdir, "run.json"),
                       {"id": rid, "job": c["id"], "name": c["name"], "kind": "logger", "started": None,
                        "ended": os.path.getmtime(src), "status": "finished", "reason": "imported from the Logger page",
                        "resumes": [], "retries": 0, "config": {}})
            os.remove(src)
        cfgs().append(c)
        log.info("logger job %s is now a job", c["name"])
    STATE.data["logger"] = []
    save()


def find_python(configured=None):
    for p in ([configured] if configured else []) + [os.path.join(HERE, "venv", "bin", "python")]:
        if p and os.access(p, os.X_OK):
            return p
    try:                                        # the gateway's own python, if it has pymeasure
        import importlib.util
        if importlib.util.find_spec("pymeasure") and importlib.util.find_spec("pyvisa_py"):
            return sys.executable
    except (ImportError, ValueError):
        pass
    return None


def start(webui_module, state, cfg=None):
    global W, STATE, PYTHON, JOBS_DIR, USER_SCRIPTS
    cfg = cfg or {}
    W, STATE = webui_module, state
    STATE.data.setdefault("jobs", [])
    JOBS_DIR = os.path.join(state.dir, "jobs")
    USER_SCRIPTS = os.path.join(state.dir, "scripts")
    os.makedirs(os.path.join(JOBS_DIR, ".home"), exist_ok=True)
    os.makedirs(USER_SCRIPTS, exist_ok=True)
    PYTHON = find_python(cfg.get("python"))
    if not PYTHON:
        log.warning("no python with pymeasure and pyvisa-py found: script jobs can't run "
                    "(logger jobs can). install.sh sets up %s", os.path.join(HERE, "venv"))
    if hasattr(W.GW, "OWNERS"):
        W.GW.JOB_EXCLUSIVE = _exclusive_for_label
    with LOCK:
        _migrate_loggers()
        _resume_at_boot()
    threading.Thread(target=_loop, daemon=True, name="jobs").start()
    n = sum(1 for c in cfgs() if c.get("active"))
    log.info("jobs: %d defined, %d active; scripts run with %s", len(cfgs()), n, PYTHON or "-")
