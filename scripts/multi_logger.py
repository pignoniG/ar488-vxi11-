"""Log several instruments into one file (plain script, no pymeasure procedure).

Each line of "channels" is an instrument and what to send it, for example
    k2000 :FETCH?
    hp3456 T3
The first number of every reply goes into a column named after the instrument.

mode "query": each instrument is asked in turn. mode "trigger": all instruments
are triggered together (a GPIB GET each, back to back), then each is read: a
channel line gives the query to read the result with, or "-" to just read
(HP 3456A in T4 hold mode: "hp3456 -"). Set the instruments up to measure on a
bus trigger.

setup: lines "instrument commands", sent at the start (also after a gateway
restart), after a connection error and whenever a reply doesn't match "expect".
expect: lines "instrument pattern", a regular expression the whole reply must
match, or len=N for its length. An HP 3456A that lost power answers in 6-digit
format, so "hp3456 len=13" (7-digit format) catches it and sends the setup again.
raw: also keep every reply as text in a column instrument_raw.
settle: lines "instrument target tolerance_%": before logging, wait until every
listed instrument is within tolerance of its target for settle_count readings.
"""
import re
import time

import gwjob
import pyvisa

PARAMETERS = {
    "channels": "k2000 :FETCH?\nhp3456 T3",
    "mode": "query",
    "setup": "hp3456 H F1 R1 T4",
    "expect": "",
    "raw": False,
    "settle": "",
    "settle_count": 5,
    "settle_timeout_s": 0.0,
    "interval_s": 10.0,
    "duration_s": 0.0,
    "timeout_s": 10.0,
}
p = {**PARAMETERS, **gwjob.params}
NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
TRIGGER = str(p["mode"]).strip().lower() == "trigger"


def lines(text):
    for line in str(text).splitlines():
        name, _, rest = line.strip().partition(" ")
        if name and rest.strip():
            yield name, rest.strip()


channels = list(lines(p["channels"]))
setup = {}
for name, cmd in lines(p["setup"]):
    setup.setdefault(name, []).append(cmd)
expect = {}
for name, pat in lines(p["expect"]):
    expect[name] = (lambda n: lambda s: len(s) == n)(int(pat[4:])) if pat.startswith("len=") \
        else (lambda r: lambda s: r.fullmatch(s) is not None)(re.compile(pat))
settle = {}
for name, spec in lines(p["settle"]):
    target, tol = (float(x) for x in spec.split()[:2])
    settle[name] = (target, tol)

rm = pyvisa.ResourceManager()
devs = {}


def connect(name):
    if name in devs:
        try:
            devs[name].close()
        except Exception:               # noqa: BLE001
            pass
    devs[name] = rm.open_resource(gwjob.resource(name))
    devs[name].timeout = float(p["timeout_s"]) * 1000
    for cmd in setup.get(name, []):
        devs[name].write(cmd)


def send_setup(name, why):
    print(f"{name}: {why}, sending the setup again", flush=True)
    try:
        connect(name)
    except pyvisa.errors.VisaIOError as e:
        print(f"{name}: {e}", flush=True)
    time.sleep(1)


def fetch(name, cmd):
    """One reply: the query, or a plain read after a trigger ("-")."""
    return devs[name].read() if TRIGGER and cmd == "-" else devs[name].query(cmd)


def measure():
    """{name: (value, raw reply)} for every channel; resends the setup and asks
    again once when a reply is missing or doesn't look right."""
    if TRIGGER:
        gwjob.trigger_group([n for n, _ in channels])
    out = {}
    for name, cmd in channels:
        for attempt in (1, 2):
            try:
                raw = fetch(name, cmd).strip()
            except pyvisa.errors.VisaIOError as e:
                raw, problem = None, str(e)
            else:
                problem = None if expect.get(name, lambda s: True)(raw) else f"unexpected reply {raw!r}"
            if problem is None:
                break
            if attempt == 1:
                send_setup(name, problem)
                if TRIGGER:
                    gwjob.trigger_group([name])
        m = NUMBER.search(raw) if raw and problem is None else None
        out[name] = (float(m.group(0)) if m else "", raw or "")
    return out


for name in dict.fromkeys([n for n, _ in channels] + list(setup)):
    connect(name)
time.sleep(1)

if settle:
    gwjob.wait_stable(lambda: {n: v for n, (v, _) in measure().items()}, settle,
                      count=int(p["settle_count"]), interval=float(p["interval_s"]),
                      timeout=float(p["settle_timeout_s"]))

t0 = gwjob.run_started
nxt = time.time()
while not gwjob.should_stop():
    row = {"time": time.time()}
    for name, (value, raw) in measure().items():
        row[name] = value
        if p["raw"]:
            row[f"{name}_raw"] = raw
    gwjob.record(**row)
    if p["duration_s"] and time.time() - t0 >= float(p["duration_s"]):
        break
    nxt += float(p["interval_s"])
    if gwjob.sleep(max(0, nxt - time.time())):
        break
for d in devs.values():
    d.close()
