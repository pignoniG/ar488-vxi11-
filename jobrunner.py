"""Runs one gateway job script in its own process (started by jobs.py).

    jobrunner.py run <run_dir>          run the job described in <run_dir>/spec.json
    jobrunner.py describe <script.py>   print the script's parameters as JSON

A script is either
  * a pymeasure Procedure: a module defining a Procedure subclass. It runs like
    under pymeasure's Worker: startup(), execute(), shutdown(), with emit() and
    should_stop() wired up, and the results go to data.csv in pymeasure's own
    format (pymeasure.experiment.Results.load reads it back), or
  * a plain script, which simply runs and can use the gwjob module for its
    parameters, results file and stop flag. Its defaults come from a
    module-level PARAMETERS = {"name": default, ...} dictionary.

This file runs with the jobs virtualenv's python (pymeasure, pyvisa, pyvisa-py),
not inside the gateway.
"""
import ast
import importlib.util
import json
import logging
import os
import signal
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("PYVISA_LIBRARY", "@py")      # pyvisa-py: VXI-11 to the gateway

import gwjob  # noqa: E402

log = logging.getLogger("job")


# ---- describing a script (for the web page's parameter form) -------------------
def _procedure_classes_ast(tree):
    out = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for b in node.bases:
                name = b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "")
                if name.endswith("Procedure"):
                    out.append(node.name)
    return out


def _load(path):
    spec = importlib.util.spec_from_file_location("gwjob_script", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gwjob_script"] = mod
    sys.path.insert(0, os.path.dirname(os.path.abspath(path)))
    spec.loader.exec_module(mod)
    return mod


def _procedure_class(mod, wanted=None):
    from pymeasure.experiment import Procedure
    found = [v for v in vars(mod).values()
             if isinstance(v, type) and issubclass(v, Procedure) and v is not Procedure
             and v.__module__ == mod.__name__]
    if wanted:
        found = [c for c in found if c.__name__ == wanted] or found
    # the most derived one: a script may define a base procedure and a subclass
    found.sort(key=lambda c: len(c.__mro__), reverse=True)
    return found[0] if found else None


def _jsonable(v):
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    try:
        return float(v)
    except (TypeError, ValueError):
        return str(v)


def describe(path):
    with open(path) as f:
        src = f.read()
    tree = ast.parse(src, path)
    doc = ast.get_docstring(tree) or ""
    classes = _procedure_classes_ast(tree)
    if not classes:
        params = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "PARAMETERS" for t in node.targets):
                try:
                    params = ast.literal_eval(node.value)
                except ValueError:
                    pass
        return {"kind": "script", "doc": doc, "columns": [],
                "parameters": [{"name": k, "label": k, "type": type(v).__name__ if v is not None else "str",
                                "default": _jsonable(v)} for k, v in params.items()]}
    mod = _load(path)
    cls = _procedure_class(mod)
    from pymeasure.experiment import parameters as P
    out = []
    objs = cls().parameter_objects()
    # declaration order (pymeasure sorts them by name)
    order = [n for c in reversed(cls.__mro__) for n in vars(c) if n in objs]
    for name in sorted(objs, key=lambda n: order.index(n) if n in order else len(order)):
        p = objs[name]
        d = {"name": name, "label": p.name, "default": _jsonable(p.default),
             "units": getattr(p, "units", None) or ""}
        if isinstance(p, P.BooleanParameter):
            d["type"] = "bool"
        elif isinstance(p, P.IntegerParameter):
            d.update(type="int", min=p.minimum, max=p.maximum)
        elif isinstance(p, P.FloatParameter):
            d.update(type="float", min=_jsonable(p.minimum), max=_jsonable(p.maximum))
        elif isinstance(p, P.ListParameter):
            d.update(type="choice", choices=[_jsonable(c) for c in p.choices])
        else:
            d["type"] = "str"
        out.append(d)
    return {"kind": "procedure", "class": cls.__name__,
            "doc": (cls.__doc__ or doc or "").strip(), "parameters": out,
            "columns": list(getattr(cls, "DATA_COLUMNS", []))}


# ---- running ------------------------------------------------------------------
def _write_result(run_dir, d):
    tmp = os.path.join(run_dir, "result.json.tmp")
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, os.path.join(run_dir, "result.json"))


def run_procedure(cls, params, run_dir):
    from pymeasure.experiment import Results
    from pymeasure.experiment.procedure import ProcedureStatus
    from pymeasure.experiment.results import CSVFormatter

    proc = cls()
    unknown = [k for k in params if k not in proc.parameter_objects()]
    if unknown:
        log.warning("ignoring parameters %s: %s doesn't have them", ", ".join(unknown), cls.__name__)
    proc.set_parameters({k: v for k, v in params.items() if k not in unknown})
    proc.check_parameters()
    data = os.path.join(run_dir, "data.csv")
    results = None
    if os.path.exists(data) and os.path.getsize(data):
        # resuming: append to the file (Results() would load all of it with pandas)
        formatter = CSVFormatter(columns=cls.DATA_COLUMNS)
        log.info("resuming: appending to data.csv")
    else:
        results = Results(proc, data)
        formatter = results.formatter
    lock = threading.Lock()
    f = open(data, "a", encoding=Results.ENCODING)
    rows = 0

    def emit(topic, record):
        nonlocal rows
        if topic == "results":
            recs = [record]
        elif topic == "batch results":
            if isinstance(record, dict):        # {column: [values]}
                n = max((len(v) for v in record.values()), default=0)
                recs = [{k: v[i] for k, v in record.items()} for i in range(n)]
            else:
                recs = list(record)
        elif topic == "progress":
            gwjob.progress(percent=record)
            return
        else:
            return
        with lock:
            for r in recs:
                f.write(formatter.format(r) + "\n")
                rows += 1
            f.flush()

    proc.should_stop = gwjob.should_stop
    proc.emit = emit
    proc.is_last = lambda: True
    proc.status = ProcedureStatus.RUNNING
    gwjob.progress(percent=0)
    status, error = "Finished", None
    try:
        proc.startup()
        if not gwjob.should_stop():
            proc.evaluate_metadata()
            if results is not None:
                f.flush()
                results.store_metadata()
            proc.execute()
    except Exception:
        status, error = "Failed", traceback.format_exc().strip().splitlines()[-1]
        log.exception("procedure failed")
    finally:
        try:
            proc.shutdown()
        except Exception:
            log.exception("shutdown() failed")
            if status != "Failed":
                status, error = "Failed", "shutdown() failed"
        f.close()
    if status == "Finished" and gwjob.should_stop():
        status = "Aborted"
    elif status == "Finished":
        gwjob.progress(percent=100)
    return status, error, rows


def run(run_dir):
    with open(os.path.join(run_dir, "spec.json")) as f:
        spec = json.load(f)
    got_signal = []

    def on_signal(signum, frame):
        got_signal.append(signum)
        if len(got_signal) == 1:
            log.info("stop requested (signal %d)", signum)
            gwjob.request_stop()
        else:
            raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    os.chdir(run_dir)
    t0 = time.time()
    log.info("%s %s with %s", "resuming" if gwjob.resumed else "starting",
             os.path.basename(spec["script"]), json.dumps(spec.get("params", {})))
    status, error, rows = "Finished", None, None
    try:
        with open(spec["script"]) as fh:
            is_proc = bool(_procedure_classes_ast(ast.parse(fh.read())))
        if is_proc:
            cls = _procedure_class(_load(spec["script"]), spec.get("procedure"))
            status, error, rows = run_procedure(cls, spec.get("params", {}), run_dir)
        else:
            _load(spec["script"])               # a plain script runs on import
            if gwjob.should_stop():
                status = "Aborted"
    except SystemExit as e:
        if e.code not in (None, 0):
            status, error = "Failed", f"exit({e.code})"
    except KeyboardInterrupt:
        status = "Aborted"
    except Exception:
        status, error = "Failed", traceback.format_exc().strip().splitlines()[-1]
        log.exception("script failed")
    _write_result(run_dir, {"status": status, "error": error, "rows": rows,
                            "signal": got_signal[0] if got_signal else None,
                            "seconds": round(time.time() - t0, 3)})
    log.info("%s after %.1f s%s", status.lower(), time.time() - t0, f": {error}" if error else "")
    return 1 if status == "Failed" else 0


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("pyvisa").setLevel(logging.WARNING)
    # optional pymeasure extras (ZMQ, IPython) that jobs don't use
    for name in ("pymeasure.experiment.listeners", "pymeasure.experiment.workers",
                 "pymeasure.experiment.experiment"):
        logging.getLogger(name).setLevel(logging.ERROR)
    if len(sys.argv) == 3 and sys.argv[1] == "describe":
        try:
            print(json.dumps(describe(sys.argv[2])))
        except Exception as e:
            print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "run":
        return run(sys.argv[2])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
