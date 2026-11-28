"""Log several instruments into one file (plain script, no pymeasure procedure).

Each line of "channels" is an instrument and the query to send it, for example
    k2000 :FETCH?
    hp3456 T3
The first number of every reply goes into a column named after the instrument.
"""
import re
import time

import gwjob
import pyvisa

PARAMETERS = {
    "channels": "k2000 :FETCH?\nhp3456 T3",
    "setup": "hp3456 H F1 R1 T4",
    "interval_s": 10.0,
    "duration_s": 0.0,
    "timeout_s": 10.0,
}
p = {**PARAMETERS, **gwjob.params}
NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def lines(text):
    for line in str(text).splitlines():
        name, _, cmd = line.strip().partition(" ")
        if name and cmd.strip():
            yield name, cmd.strip()


rm = pyvisa.ResourceManager()
devs = {}
for name, _ in list(lines(p["channels"])) + list(lines(p["setup"])):
    if name not in devs:
        devs[name] = rm.open_resource(gwjob.resource(name))
        devs[name].timeout = float(p["timeout_s"]) * 1000
for name, cmd in lines(p["setup"]):
    devs[name].write(cmd)
time.sleep(1)

t0 = gwjob.run_started
nxt = time.time()
channels = list(lines(p["channels"]))
while not gwjob.should_stop():
    row = {"time": round(time.time(), 3)}
    for name, query in channels:
        try:
            m = NUMBER.search(devs[name].query(query))
            row[name] = float(m.group(0)) if m else ""
        except pyvisa.errors.VisaIOError as e:
            print(f"{name}: {e}", flush=True)
            row[name] = ""
    gwjob.record(**row)
    if p["duration_s"] and time.time() - t0 >= float(p["duration_s"]):
        break
    nxt += float(p["interval_s"])
    if gwjob.sleep(max(0, nxt - time.time())):
        break
for d in devs.values():
    d.close()
