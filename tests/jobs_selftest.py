"""Self-test of jobs and the jobs web API, without hardware or a running gateway.

Starts the web server and the job manager in this process on a scratch state
directory and port 8091 (VXI-11 isn't started, so the real gateway is not
disturbed), then drives everything over HTTP. Script jobs need the jobs
virtualenv (/opt/ar488-vxi11/venv, or --python).

    python3 tests/jobs_selftest.py            # all phases
    python3 tests/jobs_selftest.py --keep     # keep the scratch directory
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = 8091
BASE = f"http://127.0.0.1:{PORT}"
FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


class Client:
    def __init__(self):
        self.cookie = ""

    def req(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(BASE + path, data=data, headers={
            "Content-Type": "application/json", "Cookie": self.cookie})
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                c = resp.headers.get("Set-Cookie")
                if c:
                    self.cookie = c.split(";")[0]
                raw = resp.read()
                return json.loads(raw) if resp.headers.get("Content-Type", "").startswith("application/json") else raw
        except urllib.error.HTTPError as e:
            return {"_status": e.code, **json.loads(e.read() or b"{}")}


def serve(state_dir, python):
    """Run in a child process: web API + jobs on state_dir until killed."""
    sys.path.insert(0, ROOT)
    import logging
    import types
    logging.basicConfig(level=logging.INFO, format="    server: %(name)s: %(message)s")
    import jobs
    import webui
    gw = types.SimpleNamespace(AdapterError=type("AdapterError", (Exception,), {}))
    state = webui.State(state_dir)
    webui.bind_gateway(gw, state, "/dev/null")
    if not webui.has_password():
        webui.set_password("selftest")
    jobs.start(webui, state, {"python": python})
    srv = webui.Server(("127.0.0.1", PORT), webui.Handler)
    import signal
    import threading

    def stop(*a):
        jobs.shutdown()
        os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    signal.pause()


def start_server(state_dir, python):
    p = subprocess.Popen([sys.executable, __file__, "--serve", state_dir, "--python", python])
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/api/jobs", timeout=1)
            return p
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("server didn't start")


def stop_server(p):
    p.terminate()
    p.wait(20)


def wait_for(fn, timeout, step=0.5):
    t = time.time() + timeout
    while time.time() < t:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def job(c, jid):
    return next(j for j in c.req("/api/jobs")["jobs"] if j["id"] == jid)


def rows(c, jid, rid):
    return c.req(f"/api/jobs/{jid}/runs/{rid}/data")["rows"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve")
    ap.add_argument("--python", default="/opt/ar488-vxi11/venv/bin/python")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if a.serve:
        return serve(a.serve, a.python)

    d = tempfile.mkdtemp(prefix="gw-jobs-")
    print(f"state in {d}")
    srv = start_server(d, a.python)
    c = Client()
    try:
        print("auth and scripts")
        r = c.req("/api/jobs/save", {"name": "x"})
        check(r.get("_status") == 403, "changes need a login")
        check(c.req("/api/login", {"password": "selftest"}).get("ok"), "login")
        names = [s["name"] for s in c.req("/api/scripts")["scripts"]]
        check({"dmm_logger.py", "multi_logger.py", "simulated_data.py"} <= set(names), f"built-in scripts {names}")
        desc = c.req("/api/scripts/builtin/simulated_data.py/describe")
        check(desc.get("kind") == "procedure" and len(desc["parameters"]) == 5, "describe a procedure")

        print("run, live data, stop")
        r = c.req("/api/jobs/save", {"name": "sim", "kind": "script", "script": "builtin/simulated_data.py",
                                     "params": {"interval": 0.2}, "start": True})
        jid = r["id"]
        check(wait_for(lambda: job(c, jid)["running"], 10), "job running")
        rid = job(c, jid)["run"]
        check(wait_for(lambda: len(rows(c, jid, rid)) >= 5, 15), "data rows arrive")
        cols = c.req(f"/api/jobs/{jid}/runs/{rid}/data")["columns"]
        check(cols == ["Time", "Elapsed (s)", "Value (V)"], f"columns {cols}")
        off = c.req(f"/api/jobs/{jid}/runs/{rid}/data")["offset"]
        time.sleep(1)
        more = c.req(f"/api/jobs/{jid}/runs/{rid}/data?offset={off}")["rows"]
        check(0 < len(more) < 10, f"incremental read gives only new rows ({len(more)})")

        print("gateway restart: the run continues")
        n_before = len(rows(c, jid, rid))
        stop_server(srv)
        info = json.load(open(os.path.join(d, "jobs", jid, rid, "run.json")))
        check(info["status"] == "running", "run still marked running after shutdown")
        srv = start_server(d, a.python)
        c.req("/api/login", {"password": "selftest"})
        check(wait_for(lambda: job(c, jid)["running"], 10), "job resumed after restart")
        check(job(c, jid)["run"] == rid, "same run")
        check(wait_for(lambda: len(rows(c, jid, rid)) > n_before + 3, 15), "rows appended to the same file")
        r = rows(c, jid, rid)
        check(r[n_before][1] > r[n_before - 1][1], "elapsed time carries on after the resume")
        info = c.req(f"/api/jobs/{jid}/runs/{rid}")
        check(len(info.get("resumes", [])) == 1, f"resume recorded: {info.get('resumes')}")
        with open(os.path.join(d, "jobs", jid, rid, "data.csv")) as f:
            check(sum(1 for line in f if line.startswith("Time,")) == 1, "one header line")

        print("pause, gateway restart while paused, resume")
        check(c.req(f"/api/jobs/{jid}/pause", {}).get("ok"), "pause")
        check(wait_for(lambda: not job(c, jid)["running"], 20), "runner stopped")
        j = job(c, jid)
        check(j["active"] and j.get("paused") and j["run_info"]["status"] == "paused", f"paused: {j['run_info']['status']}")
        n_paused = len(rows(c, jid, rid))
        time.sleep(2)
        check(len(rows(c, jid, rid)) == n_paused, "no rows while paused")
        check(c.req(f"/api/jobs/{jid}/pause", {}).get("ok"), "pausing again is harmless")
        stop_server(srv)
        srv = start_server(d, a.python)
        c.req("/api/login", {"password": "selftest"})
        time.sleep(2)
        j = job(c, jid)
        check(not j["running"] and j.get("paused") and j["run_info"]["status"] == "paused", "still paused after restart")
        check(c.req(f"/api/jobs/{jid}/resume", {}).get("ok"), "resume")
        check(wait_for(lambda: job(c, jid)["running"], 10), "running again")
        check(job(c, jid)["run"] == rid and not job(c, jid).get("paused"), "same run")
        check(wait_for(lambda: len(rows(c, jid, rid)) > n_paused + 3, 15), "rows appended after the pause")
        nt = [n["text"] for n in c.req(f"/api/jobs/{jid}/runs/{rid}/notes")["notes"]]
        check(len(nt) == 2 and nt[0].startswith("paused") and nt[1].startswith("resumed"), f"pause notes {nt}")
        check(c.req(f"/api/jobs/{jid}/runs/{rid}")["paused_s"] >= 4, "paused time recorded")
        check(job(c, jid)["run_info"]["reason"] == "", "the reason is cleared on resume")
        check(c.req(f"/api/jobs/{jid}/resume", {}).get("_status") == 400, "resume when not paused is refused")

        c.req(f"/api/jobs/{jid}/stop", {})
        check(wait_for(lambda: not job(c, jid)["running"], 20), "stopped")
        j = job(c, jid)
        check(not j["active"] and j["run_info"]["status"] == "stopped", f"run status {j['run_info']['status']}")
        files = [f["name"] for f in c.req(f"/api/jobs/{jid}/runs/{rid}/files")["files"]]
        check({"data.csv", "output.log", "run.json"} <= set(files), f"run files {files}")
        csv = c.req(f"/api/jobs/{jid}/runs/{rid}/file/data.csv")
        check(isinstance(csv, bytes) and csv.startswith(b"#Procedure"), "download data.csv")
        check("resuming" in c.req(f"/api/jobs/{jid}/runs/{rid}/log")["log"], "output log")

        print("schedule: start in 3 s, 3 s per run, every 8 s")
        t0 = time.time()
        r = c.req("/api/jobs/save", {"name": "sched", "kind": "script", "script": "builtin/simulated_data.py",
                                     "params": {"interval": 0.2}, "start_at": t0 + 3, "stop_after_s": 3,
                                     "repeat_s": 8, "start": True})
        sid = r["id"]
        time.sleep(1)
        check(not job(c, sid)["running"] and job(c, sid)["next_start"], "armed, not running yet")
        check(wait_for(lambda: job(c, sid)["running"], 6), "started at its time")
        runs = wait_for(lambda: (lambda rs: rs if len(rs) >= 2 else None)(c.req(f"/api/jobs/{sid}/runs")["runs"]), 16)
        runs = runs or c.req(f"/api/jobs/{sid}/runs")["runs"]
        check(len(runs) >= 2, f"repeated ({len(runs)} runs)")
        first = runs[-1]
        check(first["status"] == "finished" and first["reason"] == "time limit", f"first run ended by its time limit ({first['status']}, {first['reason']})")
        check(abs(first["started"] - (t0 + 3)) < 2.5, "first run started on time")
        check(abs((runs[-2]["started"] - first["started"]) - 8) < 2.5, "second run 8 s later")
        c.req(f"/api/jobs/{sid}/stop", {})

        print("failing script: retries, then fails")
        r = c.req("/api/scripts/save", {"name": "fail.py", "source": "import gwjob\ngwjob.record(x=1)\nraise RuntimeError('boom')\n"})
        check(r.get("ref") == "user/fail.py", "save a script")
        r = c.req("/api/scripts/save", {"name": "bad.py", "source": "def (:\n"})
        check("syntax error" in r.get("error", ""), "syntax errors are refused")
        r = c.req("/api/jobs/save", {"name": "fail", "kind": "script", "script": "user/fail.py",
                                     "retry_delay_s": 1, "max_retries": 2, "start": True})
        fid = r["id"]
        j = wait_for(lambda: (lambda j: j if j["run_info"] and j["run_info"]["status"] == "failed" else None)(job(c, fid)), 40)
        j = j or job(c, fid)
        check(j["run_info"]["status"] == "failed" and "boom" in (j["run_info"]["reason"] or ""), f"failed: {j['run_info']}")
        check(j["run_info"]["retries"] == 2 and not j["active"], f"retried twice ({j['run_info']['retries']})")
        frows = rows(c, fid, j["run"])
        check(len(frows) == 3, f"each attempt appended its row ({len(frows)})")
        r = c.req("/api/scripts/delete", {"ref": "user/fail.py"})
        check("used by" in r.get("error", ""), "a script in use can't be deleted")

        print("plain script with parameters and progress")
        src = ("import gwjob\nPARAMETERS = {'n': 3, 'label': 'a'}\np = {**PARAMETERS, **gwjob.params}\n"
               "for i in range(int(p['n'])):\n    gwjob.record(i=i, label=p['label'])\n    gwjob.progress(100*(i+1)/int(p['n']), f'point {i}')\n")
        c.req("/api/scripts/save", {"name": "plain.py", "source": src})
        desc = c.req("/api/scripts/user/plain.py/describe")
        check(desc.get("kind") == "script" and [p["name"] for p in desc["parameters"]] == ["n", "label"], "describe a plain script")
        r = c.req("/api/jobs/save", {"name": "plain", "kind": "script", "script": "user/plain.py",
                                     "params": {"n": 5, "label": "b"}, "start": True})
        pid = r["id"]
        j = wait_for(lambda: (lambda j: j if j["run_info"] and j["run_info"]["status"] == "finished" else None)(job(c, pid)), 20)
        j = j or job(c, pid)
        check(j["run_info"]["status"] == "finished" and not j["active"], "plain script finished")
        data = c.req(f"/api/jobs/{pid}/runs/{j['run']}/data")
        check(data["columns"] == ["time", "i", "label"] and len(data["rows"]) == 5, f"plain script data {data['columns']} {len(data['rows'])}")
        check(j.get("progress", {}).get("message") == "point 4", "progress message")

        print("full precision, raw text, CSV since, latest, notes")
        src = ("import gwjob, numpy\n"
               "for i in range(4):\n"
               "    gwjob.record(time=1000.0 + i, v=numpy.float64(10.000909123456789) + i, v_raw=f'+1{i}.000909E+0')\n")
        c.req("/api/scripts/save", {"name": "prec.py", "source": src})
        r = c.req("/api/jobs/save", {"name": "prec", "kind": "script", "script": "user/prec.py", "start": True})
        qid = r["id"]
        j = wait_for(lambda: (lambda j: j if j["run_info"] and j["run_info"]["status"] == "finished" else None)(job(c, qid)), 20)
        j = j or job(c, qid)
        qrun = j["run"]
        with open(os.path.join(d, "jobs", qid, qrun, "data.csv")) as f:
            body = f.read()
        check("10.00090912345679" in body and "np.float64" not in body, "numpy floats at full precision")
        data = c.req(f"/api/jobs/{qid}/runs/{qrun}/data")
        check(data["rows"][0][2] == "+10.000909E+0" and data["rows"][0][1] == 10.00090912345679,
              f"raw column stays text in the API: {data['rows'][0]}")
        since = c.req(f"/api/jobs/{qid}/runs/{qrun}/data.csv?since=1002")
        check(isinstance(since, bytes) and since.decode().splitlines() == [
            "time,v,v_raw", "1002.0,12.00090912345679,+12.000909E+0", "1003.0,13.00090912345679,+13.000909E+0"],
            f"data.csv since a time: {since!r}")
        lt = c.req(f"/api/jobs/{qid}/latest")
        check(lt["run"] == qrun and lt["row"]["v"] == 13.00090912345679 and lt["last"]["v_raw"]["value"] == "+13.000909E+0",
              "latest values")
        r = c.req(f"/api/jobs/{qid}/runs/{qrun}/note", {"t": 1001.5, "text": "lead swapped"})
        check(r.get("ok") and r["notes"][0]["text"] == "lead swapped", "add a note")
        data = c.req(f"/api/jobs/{qid}/runs/{qrun}/data")
        check([n["t"] for n in data["notes"]] == [1001.5], "notes come with the data")
        r = c.req(f"/api/jobs/{qid}/runs/nosuchrun/note", {"text": "x"})
        check(r.get("_status") == 400, "note on a missing run is refused")
        check(job(c, qid)["exclusive"] is True and job(c, qid)["local_at_end"] is False, "instrument options default")

        print("imported data files")
        def upload(name, raw, client=c):
            r = urllib.request.Request(f"{BASE}/api/datasets/upload?name={name}", data=raw, method="POST",
                                       headers={"Content-Type": "text/csv", "Cookie": client.cookie})
            try:
                with urllib.request.urlopen(r, timeout=30) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return {"_status": e.code, **json.loads(e.read() or b"{}")}
        check(upload("x", b"time,v\n1796900000,1\n", Client()).get("_status") == 403, "importing needs a login")
        r = upload("room", "Datum;Zeit;Temp\n10.12.2026;10:00:00;20,5\n10.12.2026;10:00:10;20,75\n".encode())
        ds = r.get("dataset", {})
        check(r.get("ok") and ds.get("rows") == 2 and ds.get("columns") == ["Temp"], f"import a European CSV: {r}")
        check(any(x["id"] == ds.get("id") for x in c.req("/api/datasets")["datasets"]), "listed")
        raw = c.req(f"/api/datasets/{ds.get('id')}/series?cols=Temp")
        import struct
        n = struct.unpack("<I", raw[:4])[0]
        meta = json.loads(raw[4:4 + n])
        off = (4 + n + 7) // 8 * 8
        vals = struct.unpack("<4d", raw[off:off + 32])
        check(meta["numeric"] == ["Temp"] and vals[2:] == (20.5, 20.75), f"series of a data file {vals}")
        check(upload("bad", b"elapsed,v\n0,1\n1,2\n").get("_status") == 400, "elapsed seconds are refused")
        check(c.req(f"/api/datasets/{ds.get('id')}/delete", {}).get("ok"), "delete a data file")
        check(c.req(f"/api/datasets/{ds.get('id')}").get("_status") == 404, "gone")

        print("delete")
        c.req(f"/api/jobs/{pid}/delete", {})
        check(not os.path.exists(os.path.join(d, "jobs", pid)), "job directory removed")
        check(all(j["id"] != pid for j in c.req("/api/jobs")["jobs"]), "job gone")
        r = c.req(f"/api/jobs/{jid}/runs/{rid}/file/../../../state.json")
        check(isinstance(r, dict) and r.get("_status") in (400, 404), "no path traversal")
    finally:
        stop_server(srv)
        if not a.keep:
            shutil.rmtree(d, ignore_errors=True)
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED: ' + '; '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
