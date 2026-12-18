# AR488 → VXI-11 network gateway

Exposes every instrument on the Pi's AR488 USB-GPIB adapters as a standard
VXI-11 (LXI) network instrument. Any VISA (NI-VISA, Keysight IO Libraries,
PyVISA/pyvisa-py, LabVIEW, MATLAB, python-vxi11, …) can reach them with:

```
TCPIP::<pi-ip>::gpib0,16::INSTR      # bus gpib0, GPIB address 16 (Keithley 2000)
TCPIP::<pi-ip>::gpib1,5::INSTR       # bus gpib1, GPIB address 5
TCPIP::<pi-ip>::inst0::INSTR         # the gateway itself (see "Gateway queries")
TCPIP::<pi-ip>::asrl0::INSTR         # an RS-232 instrument on a USB serial cable
TCPIP::<pi-ip>::k2000::INSTR         # any instrument by an alias set on the web page
```

## Layout

| file | what |
|---|---|
| `ar488_vxi11.py` | the gateway (AR488 serial driver + VXI-11 device handlers) |
| `webui.py`, `web/index.html` | web interface on port 8080 (monitoring, settings, console, jobs) |
| `jobs.py`, `jobrunner.py`, `gwjob.py` | jobs: scheduling and runs (in the gateway), the runner for scripts (own process, jobs virtualenv), helpers for scripts |
| `series.py` | a run's numeric columns by time interval, for the results plots |
| `datasets.py` | CSV files imported for the results view (other data) |
| `scripts/` | built-in job scripts: DMM logger and simulated data (pymeasure procedures), multi-instrument logger (plain script) |
| `vxi11_server/` | vendored [python-vxi11-server](https://github.com/coburnw/python-vxi11-server) @52ecfba, patched (see below) |
| `ar488-vxi11.toml` | config → `/etc/ar488-vxi11.toml` (buses and per-bus options) |
| `ar488-vxi11.service` | systemd unit (runs as user `ar488gw`, group `dialout`) |
| `avahi/` | mDNS announcement of the gateway, written to `/etc/avahi/services/` by `install.sh` |
| `install.sh` | installs to `/opt/ar488-vxi11`, enables rpcbind + the service |
| `test_client.py` | PyVISA client for testing / scanning a bus over the network |
| `tests/hw_tests.py` | tests against the bench instruments (parallel use, FIFO, locks, binary, speed) |
| `tests/jobs_selftest.py` | jobs and their web API without hardware: runs, resume after restart, schedules, retries |
| `tests/security_selftest.py` | login lockout, Host/Origin checks, login-only pages, address allowlist |
| `tests/logger_selftest.py` | query-logger jobs against a fake instrument: reply numbers into named columns, overflow as empty, resumed runs |
| `tests/listen_selftest.py` | listen mode for RS-232 devices that send readings by themselves, on a pseudo-terminal |
| `tests/replug_selftest.py` | unplugged adapters are noticed and reconnected, without hardware |
| `tests/series_selftest.py` | the results plots' data: columns, intervals, block means, growing and rewritten files |
| `tests/srq_selftest.py` | SRQ events with a simulated bus: interrupt channel, autopoll status byte, several links |
| `docs/firmware.md` | AR488 firmware: the patches, build, flash, restore, adapter details |

## Install / update

```
./install.sh
journalctl -u ar488-vxi11 -f
```

`install.sh` won't overwrite an existing `/etc/ar488-vxi11.toml`. Edit that file to change settings.
It also sets up `/opt/ar488-vxi11/venv` with pymeasure (from the
[pignoniG/pymeasure](https://github.com/pignoniG/pymeasure) fork, branch `gpibpi`, which has the
drivers for these instruments) and pyvisa-py, for script jobs. `SKIP_VENV=1 ./install.sh` leaves
that virtualenv alone; `PYMEASURE=<pip requirement>` installs pymeasure from somewhere else.

## Adapters and instruments

| bus | adapter | firmware |
|---|---|---|
| gpib0 | Nano clone, CH340 | AR488 0.53.46-gpibpi2, 500000 baud |
| gpib1 | Nano original, FTDI FT232R `AC008SFE` | AR488 0.53.46-gpibpi2, 500000 baud |
| gpib2 | Nano clone, CH340 | AR488 0.53.46-gpibpi2, 500000 baud |

**Each adapter carries its bus name** in its own EEPROM (`++id name`). At
startup the gateway probes every USB serial port and assigns buses by the
stored name, so adapters can go in any USB socket and boot order doesn't
matter. An adapter that reports a different name from the bus it would be
opened as is refused (also when a `port` is pinned in the config).

To name a new adapter (once, with the gateway stopped):

```
sudo systemctl stop ar488-vxi11
python3 -c "import serial,time; s=serial.Serial('/dev/ttyUSB0',500000); time.sleep(2.5); s.write(b'++id name gpib3\n++savecfg\n'); time.sleep(0.5)"
```

(Use 115200 for an adapter with stock firmware.)

then add `[[interface]] name = "gpib3"` to `/etc/ar488-vxi11.toml` and start the
gateway again.

All adapters use SN75160/SN75161 bus drivers (TE = D6, DC = D13). They run
AR488 from the fork [pignoniG/AR488](https://github.com/pignoniG/AR488), branch
`gpibpi`. What it changes, and how to build and flash it, is in
[docs/firmware.md](docs/firmware.md).

**Firmware requirements:** the gateway works with stock 0.51.x and with 0.53.46
*with two fixes* (both in the fork). Stock 0.53.46 sends the end-of-reply marker
as the text `4` instead of byte 0x04, so every read would hang until timeout.
Its `++fndl` also leaves the bus in a state where the next write is lost.
`LISTENERS?` needs 0.53 or newer. The fork's gpibpi2 additions are used when
present:
* **500000 baud.** The gateway tries 500000, then 115200.
* **Escaped end-of-reply marker** (`++eot_escape`): binary-safe reads, and no
  20 ms wait at the end of each reply.
* **256-byte input buffer** (`++rxbuf`): fewer round trips on long writes.

## RS-232 instruments

Instruments on USB-to-RS-232 cables work like GPIB instruments: same VXI-11
resource style, FIFO queue, locks, console, jobs, trace and aliases. Add them
in `/etc/ar488-vxi11.toml` as `[[serial]]` (see the comments there) or on the
web page (Settings → Add an RS-232 instrument). There, *Find settings* tries
`*IDN?` at the common speeds and line ends.

| name | instrument | port | settings |
|---|---|---|---|
| `asrl0` (alias `k2000`) | Keithley 2000 | Prolific PL2303 cable, `/dev/serial/by-id/usb-Prolific_Technology_Inc._USB-Serial_Controller_CDCIj137C01-if00-port0` | 19200 8N1, sends LF, replies end in CR |
| `temps` | 4 × DS18B20 temperature sensors (Arduino-type box, CH340) | USB socket 1.4.1: `/dev/serial/by-path/platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.4.1:1.0-port0` | 9600 8N1, **listen mode**: prints `t1=+18.25` … `t4=…`, one line every 1.1 s, so each sensor every 4.3 s, in 0.05 °C steps |

* **Messages are lines.** The configured line end is appended to every write
  (replacing any CR/LF the client sent), and a read returns one reply line
  ending in LF, whatever the instrument uses ("auto" accepts CR, LF or both).
  Clients therefore see the same thing as from a GPIB instrument.
* **Serial poll** is emulated with a status query (`stb_query = "*STB?"`)
  because RS-232 has none. **Go to local/remote** and **trigger** send the
  configured commands (`:SYST:LOC`, `:SYST:REM`, `*TRG`). **Device clear**
  flushes the buffers and sends `clear_cmd` if set. Operations with no command
  configured return "not supported".
* Use the `/dev/serial/by-id/...` port name: it identifies the cable by its USB
  serial number, so any USB socket works. **Except for adapters without a serial
  number** (most CH340s): their by-id name is only the product string, which
  several adapters can share, and the link then points at whichever came up
  last. After a reboot the `temps` box got `gpib2`'s CH340 that way. Use the
  `/dev/serial/by-path/...` name of the USB socket for those, and keep them in
  that socket. These ports are never probed for
  AR488 adapters (probing sends `++ver` at 500000/115200 baud, which an
  instrument would log as framing errors).
* The port stays open. An unplugged adapter (GPIB or RS-232) is noticed within
  about 2 s, shown as not connected, and reconnected by itself once it's back.
* Measured on the Keithley 2000 at 19200 baud: `:FETCH?` 24 ms, `*IDN?`
  about 50 ms. Binary replies containing CR or LF bytes would be split, since
  replies are lines.
* **Listen mode** (`mode = "listen"`) is for devices that print readings by
  themselves and take no queries, like the DS18B20 box. A thread reads the port
  all the time and keeps the latest value of each `key=value` (or `key: value`)
  line; a line that is just a number is stored as `value`. The gateway answers:

  | query | reply |
  |---|---|
  | `READ?` (also `FETCH?`, `MEAS?`, `DATA?`) | all values, keys in natural order: `+18.60,+18.65,+18.65,+19.00` |
  | `T1?` (any key, any case) | that value |
  | `KEYS?` | `t1,t2,t3,t4` |
  | `AGE?`, `T1:AGE?` | seconds since each value / that value was received |
  | `LINE?` | the last line received, as it came |
  | `*IDN?` | `AR488-VXI11,temps listener,0,<description>` |

  A value not updated for `stale_s` seconds (default 30, 0 = never) reads as
  `9.91E37`, SCPI's not-a-number, so a logger never records a stale value as
  real. An unknown query gets a reply starting `ERROR: unknown query`; anything
  that isn't a query is sent to the device. Serial poll isn't supported. The
  Dashboard shows the latest values. `tests/listen_selftest.py` tests it on a
  pseudo-terminal.
* The Keithley 2000 has one active interface. While it's set to RS-232, `gpib0,16`
  doesn't answer: point the `k2000` alias at whichever one is active
  (Instruments page).

## Web interface

`http://gpibpi.local:8080/` (or the Pi's IP). It runs inside the gateway, so it
sees live queues, locks and clients. It uses no external files, so it works on
a LAN without internet, and it also works on a phone.

| page | what |
|---|---|
| Dashboard | one card per bus (adapter, port, firmware, speed, instruments with activity, queue, locks), clients, Pi health, recent events |
| Instruments | every instrument seen on a bus or used, with identity, notes and **aliases**. *Scan buses* finds them (`++fndl`). *Identify* sends `*IDN?` or `ID?` (only on request, because older HP instruments don't understand `*IDN?`). *Connect* shows the VISA string and a PyVISA example. |
| Console | send commands and queries by hand, plus serial poll, device clear, trigger and local. It uses the same queue and locks as every client. Escapes `\n \r \t \xHH`; ↑ recalls history. |
| Jobs | measurements the gateway runs by itself: query loggers, scripts and pymeasure procedures, started by hand or on a schedule, continued after a reboot. Every run's results: plots of formulas over its columns (time series, Allan deviation, spectrum, histogram) over any interval, with statistics, downloads, output log. The *Scripts* tab lists the built-in scripts and holds your own. See [Jobs](#jobs). |
| Traffic | live trace of every operation on every instrument: client, data (first 160 bytes), duration, errors. Kept in memory, last 2000. |
| Clients | connected VXI-11 clients, their instruments and locks. *Disconnect* frees a lock held by a crashed program. |
| Settings | password; FIFO hold time and log level; per bus: pinned port, serial speed, no-EOI addresses and timeout, IFC on open; adapter actions (reopen, pulse IFC, store bus name in the adapter's EEPROM); RS-232 instruments: add, edit, delete, *Find settings*; list of USB serial ports and what uses them; settings backup and restore |
| System | Pi undervoltage and throttling (now, since boot, events per hour/day), temperature, gateway CPU and memory, per-bus reconnects and serial errors, event log, restart |

**Aliases** work in VISA resource strings: after naming `gpib0,16` `k2000`,
programs can open `TCPIP::gpibpi::k2000::INSTR`. The alias keeps working if the
instrument moves to another bus or address; just update it on the page.

**Access:** the overview is open to the LAN. Anything that changes something
(settings, console, jobs and scripts, adapter actions, disconnecting clients) needs the
password, and so do the traffic view, the settings backup and the source of
your own scripts. You set it on the Settings page on the first visit (at least
10 characters); until then nothing can be changed. Sessions last 12 hours.
After 5 wrong passwords from one address within 10 minutes, that address must
wait 10 minutes; after 20 from all addresses within a minute, everyone waits up
to a minute. Both are logged.

**Hardening options** (in `/etc/ar488-vxi11.toml`, read at start):

- `[security] allow = ["192.168.1.0/24"]`: only these addresses may connect to
  VXI-11 and to the web page (others get their connection closed or 403, and a
  log line). Loopback always works. It can't cover rpcbind on port 111, which
  is a system service; with nftables, for example:
  ```
  table inet gpibgw {
    chain input { type filter hook input priority 0;
      tcp dport 111 ip saddr != { 127.0.0.0/8, 192.168.1.0/24 } drop
      udp dport 111 ip saddr != { 127.0.0.0/8, 192.168.1.0/24 } drop } }
  ```
  (these lines cover IPv4; add matching `ip6 saddr` lines if clients use IPv6).
- `[web] login_to_view = true`: the whole page needs the password.
- `[web] allowed_hosts = ["gpib.example.lan"]`: other names the page is reached
  by. IP addresses, the Pi's hostname, `hostname.local` and `localhost` always
  work. Requests naming anything else get 403. This stops a website you visit
  from reading the page through DNS rebinding. Changes are also refused when
  the browser says they come from another site (`Origin`).

The page is plain HTTP: the password crosses the LAN unencrypted. Keep it on
the LAN or reach it through SSH (`ssh -L 8080:localhost:8080 gpibpi`) or a VPN.

**Storage:** settings changed on the page, aliases, notes, job definitions and the
password hash are kept in `/var/lib/ar488-vxi11/state.json` (owner-only); job
runs in `/var/lib/ar488-vxi11/jobs/<job>/<run>/` and your scripts in
`/var/lib/ar488-vxi11/scripts/`. They take precedence over
`/etc/ar488-vxi11.toml`, which stays the base config; *Use config file values*
removes a change. Port and speed changes need a *Reopen*. Everything else
applies at once. To disable the page or move it, see `[web]` in the toml. To
reset a forgotten password, stop the service and delete `web.pw` from
`state.json`.

**Logging the Keithley 2000:** use `:FETCH?`, not `READ?`. See the instruments
table below.

## Jobs

A job is a measurement the gateway runs on its own, so no PC has to stay on.

* **Query logger:** sends a query at a fixed interval (and a setup command at
  each start), records the numbers of every reply and the full reply.
  Runs inside the gateway; needs nothing else. With no *Columns* only the
  first number is logged, as `value`; with column names (`t1, t2, t3, t4`) the
  reply's numbers go into those columns in order, so one job logs all four
  sensors of `temps` with `READ?`. Missing numbers, and 9.9E37 (SCPI overflow
  or not-a-number), are logged as empty cells. A run keeps the columns it
  started with; changed names apply from the next run. *Wait until stable*
  watches the first column.
* **Script:** a pymeasure `Procedure` or a plain Python script from the
  *Scripts* tab, run by `jobrunner.py` in its own process with the jobs
  virtualenv's python. It reaches the instruments through the gateway over
  VXI-11 on 127.0.0.1, so it waits its turn in the same FIFO queue and honours
  the same locks as every other client, and the Traffic and Clients pages show
  it as `job: <name>`.

**Schedule.** Start by hand or at a time; optionally repeat every N
minutes/hours/days; stop each run when the script ends or after a time limit;
stop for good at a time.

**Pause.** To work on an instrument for a while without splitting the data
into separate runs, press **Pause**: the job stops talking to its instruments,
frees them and puts them back in local, so the front panel and other clients
can use them, but its run stays open. **Resume** continues the same run, and
`data.csv` is appended to. The pause shows as a gap in the plot and as two
notes in the run ("paused", "resumed"), and doesn't count towards the run's
time limit. A paused job stays paused across reboots. You can edit a paused
job (a new setup string, say): Resume uses the edited settings. A script job
is restarted on Resume as after a reboot (`gwjob.resumed` is true).

**Reboots and errors.** A job that was running when the gateway stopped
(reboot, power cut, `systemctl restart`) **continues the same run** when the
gateway is back: a logger or procedure appends to the same `data.csv`, and the
run records when it was resumed. It can also be set to start a new run or to
stay stopped. A script that fails is restarted after a delay (default 30 s, up
to 10 times in a row; the count resets after 10 minutes of running) and its run
continues; after that the run is marked failed with the error.

**Results.** Each start makes a run folder
`/var/lib/ar488-vxi11/jobs/<job>/<YYYYmmdd-HHMMSS>/`:

| file | what |
|---|---|
| `data.csv` | the results. A pymeasure procedure writes pymeasure's format (parameters in a `#` header), so `pymeasure.experiment.Results.load()` reads it back. |
| `output.log` | everything the script printed or logged, with resumes and errors |
| `run.json` | start, end, status (running, finished, stopped, failed), reason, resumes, retries, the job settings used |
| `progress.json` | progress and status message, if the script reports them |
| anything else | files the script writes in its working directory (the run folder) |

The Jobs page has download links for every file of the run, and plots its
results:

- **Interval:** the whole run, the last 10 min to the last week, or any span
  (From/To, or drag across a time series to zoom; *Back* returns to the
  previous one). A running run's plots follow new readings. Long intervals come
  as means of a few consecutive readings (shown next to the interval: the
  8-day, 700 000-row ADR1399 run comes as 232 000 means of 3), which keeps the
  Allan deviation right from that averaging time up; zoom in for every reading.
- **Plots:** any number, each one or more formulas over the run's columns
  (separated by `;`, e.g. `hp3456; hp3456a`: one colour each, statistics in a
  table) shown as a
  *time series* (with last, mean, std dev, min, max, peak to peak and drift per
  hour or day), an *Allan deviation* (overlapping, about 10 averaging times per
  decade, with the lowest σ also in ppm of the mean), a *Hadamard deviation*
  (the same, but blind to a steady drift), a *spectrum* (amplitude
  spectral density per √Hz by Welch's method: Hann window, 50 % overlap, linear
  trend removed per segment, never across a gap; with the white-noise floor) or
  a *scatter + line fit* against an x formula (slope with its 1σ, r²,
  residual σ: a temperature coefficient), or a *histogram*. The X axis
  can be a column instead of time (sweeps).
- **Formulas:** column names (`[odd name]` in brackets), numbers, `+ - * / ^`,
  parentheses, and `abs sqrt exp ln log10 pow min max`, value by value;
  `pt100(r)` / `pt1000(r)` / `pt100(r, r0)` for °C from a platinum sensor's
  resistance (IEC 60751 Callendar–Van Dusen); `ppm(x)` (deviation from the
  interval's mean in ppm) or `ppm(x, ref)`; `ma(x, n)` (moving average over n
  points); `mean(x)`; `t` (seconds since the interval's start). For example
  `hp3456a - hp3456` (two meters reading together), `hp3456 / 0.1` (current
  through a 0.1 Ω shunt), `pt100(value)`. `lag(x, s)` is x as it was s seconds
  earlier (a thermal lag).
  - Across several values at each point, skipping missing ones: `avg`, `sum`,
    `min`, `max`, `spread` (largest − smallest), `std`, `median`, e.g.
    `avg(t1, t2, t3, t4)` or `spread(t1, t2, t3, t4)` for the DS18B20 box. With
    one argument they work over the whole interval instead: `avg(x)` (= `mean(x)`),
    `sum(x)`, `min(x)`, `max(x)`, `spread(x)` (peak to peak), `std(x)`, `median(x)`.
  - Over time: `diff(x)` (change from the previous point), `deriv(x)` (rate per
    second; `deriv(x, 3600)` per hour; not across gaps), `detrend(x)` (x minus its
    straight-line fit over time). Also `round(x, n)`.
  - The **ƒ** button next to each formula lists the run's columns, other data's
    columns and every function with what it does (with a search box), and inserts
    the one picked at the cursor, around the selected text if any. The help (?)
    has the same list.
- **Other data:** *Add data* brings in another job's readings (the runs at the
  same time, or one run), a past run of this job, or an imported CSV file, under
  a short name; formulas use it as `name.column`. It is lined up with the run by
  time (interpolated at the run's readings, missing where it has no reading
  within 5 of its spacings; the overlap is shown) or, for a past run or a file,
  by start time, to compare two runs. A temperature coefficient: add the room
  temperature job as `room`, then plot `ppm(hp3456)` as a scatter against
  `pt100(room.value)`: the slope is in ppm/K.
- **Imported CSV files:** a time column (found by name: time, timestamp,
  date/datum, ...; else the first column; a date and a time column are
  combined) of dates and times (ISO 8601, day/month/year, day.month.year; local
  time unless they give a zone) or Unix times in s or ms, then the values.
  `,` `;` or tab separated, decimal commas allowed, `#` comment lines skipped,
  up to 64 MB. They are kept on the gateway (`<state>/datasets/`) for every
  job's results; *Delete this file* in the Add data form removes one.
- **Download shown data (CSV):** time and every plot's formula over the interval.

The plots and formulas are remembered per job in your browser. Jobs can also be
created, started, stopped and followed from other programs: see
[Web API](#web-api).

**Writing a script.** A pymeasure procedure is the most convenient: its
parameters become the job's form, and `emit("results", {...})` rows go into
`data.csv`. `should_stop()` turns true on Stop, at the scheduled end, and
when the gateway stops; return promptly then. `gwjob.resource("k2000")` gives
the VISA string of an instrument on this gateway
(`TCPIP::127.0.0.1::k2000::INSTR`); pymeasure drivers take it directly.

```python
import gwjob
from pymeasure.experiment import FloatParameter, Parameter, Procedure
from pymeasure.instruments.hp import HP3456A


class Drift(Procedure):
    """HP 3456A DC volts every minute."""

    meter = Parameter("Instrument", default="hp3456")
    interval = FloatParameter("Interval", units="s", default=60)

    DATA_COLUMNS = ["Time", "Voltage (V)"]

    def startup(self):
        self.dmm = HP3456A(gwjob.resource(self.meter))
        self.dmm.reset()
        self.dmm.function_ = "DCV"
        self.dmm.trigger_mode = "hold"

    def execute(self):
        import time
        while not self.should_stop():
            self.emit("results", {"Time": time.time(), "Voltage (V)": self.dmm.reading})
            if gwjob.sleep(self.interval):      # wakes up early on stop
                break
```

A plain script runs top to bottom with `gwjob.params` (defaults from a
module-level `PARAMETERS = {...}`), `gwjob.record(**values)` to append a row
to `data.csv`, `gwjob.should_stop()`, `gwjob.sleep()`, `gwjob.progress()` and
`gwjob.resumed` (true when continuing after a reboot or an error). See
`scripts/multi_logger.py`. `record()` stores numbers at full precision (numpy
ones too) and text as it is, so a raw reply can sit next to its value:
`gwjob.record(volts=v, volts_raw=reply)`.

More helpers for scripts:

| helper | what |
|---|---|
| `gwjob.trigger_group(["hp3456", "hp3456a"])` | trigger instruments together: a GPIB GET to each, back to back (well under a millisecond apart), buses in parallel; then read each. Set them up to measure on a bus trigger (HP 3456A `T4`, Keithley 2000 `:TRIG:SOUR BUS`) |
| `gwjob.wait_stable(read, {"hp3456": (10, 1)}, count=5)` | wait until every reading is within its tolerance (%) of its target for `count` readings in a row; shows the progress on the job page |
| `gwjob.go_to_local(["hp3456", "gpib2"])` | return instruments, or a whole bus, to front panel control |
| `gwjob.owner("hp3456")` | the job that has an instrument to itself, or None |

**Built-in `multi_logger.py`.** Several instruments into one file. `mode`
`query` asks each in turn; `trigger` triggers all of them together, then reads
each (a channel line `hp3456 -` just reads, `k2000 :FETCH?` queries). `setup`
is sent at the start, after a restart, after a connection error and whenever a
reply doesn't match `expect` (a regular expression, or `len=N`: an HP 3456A that
lost power answers in 6-digit format, 12 characters instead of 13), then the
reading is taken again. `raw` keeps every reply in an `<instrument>_raw` column.
`settle` (`hp3456 10 1`: 10 V within 1 %) waits for `settle_count` stable
readings before logging.

**Query logger** jobs have the same: an expected reply (`len=13` or a regular
expression), the setup sent again after an error or an unexpected reply, and an
optional wait until the reading is stable at a target before logging.

**Instruments of a running job.** A job has its instruments to itself while it
runs: other clients' commands are refused (VXI-11 "device locked by another
link"; NI and Keysight VISA report `VI_ERROR_RSRC_LOCKED`, pyvisa-py reports
`VI_ERROR_IO`), the console says "busy: in use by job: <name>", and `OWNER?` on
`inst0` names the job. The latest values are on the API meanwhile
(`/api/jobs/<job>/latest`). Untick *Keep its instruments to itself* to share
them. *Return its instruments to local at the end* sends go-to-local to every
instrument the job used when its run ends (not when it is retried or resumed).

**Notes.** Notes on a run ("lead swapped") are stored with it
(`notes.json`), listed under the chart and marked on it, and come with the data
in the API.

Scripts run as the gateway's user (`ar488gw`) with access to the Pi's network
and the state folder, which is why adding or editing them needs the password.

`tests/jobs_selftest.py` tests all of this without hardware: it runs the web
API and the job manager on a scratch folder and port 8091.

## Web API

Everything the web page does goes through a JSON API on the same port, so other
programs can use it too: `http://gpibpi.local:8080/api/...`.

**Requests and replies.** `GET` for reading, `POST` with a JSON body
(`Content-Type: application/json`) for everything else. Replies are JSON, except
file downloads. Errors come back as `{"error": "..."}` with status 400 (bad
request or value), 401 (log in to read this), 403 (not logged in, or refused by
the address, `Host` or `Origin` checks), 404 (no such job, run or file), 429 (too many
wrong passwords; see `Retry-After`), 502 (the adapter failed) or 500.

**Access.** `GET` is open to the LAN except `/api/trace`, `/api/export` and
`/api/scripts/user/<name>` (all of them with `[web] login_to_view`). Every `POST` except `/api/login`,
`/api/logout` and `/api/password` needs a session: log in with the web password
and send back the `gw_session` cookie. A session lasts 12 hours. The API is plain
HTTP, so keep it on the LAN or behind a VPN. Programs must send a `Host` that is
an IP address, the Pi's name or one in `[web] allowed_hosts`, and either no
`Origin` header or this page's own.

```bash
curl -s http://gpibpi.local:8080/api/jobs
curl -s -c gw.cookie -H 'Content-Type: application/json' \
     -d '{"password": "..."}' http://gpibpi.local:8080/api/login
curl -s -b gw.cookie -H 'Content-Type: application/json' \
     -d '{}' http://gpibpi.local:8080/api/jobs/1a2b3c4d/stop
```

```python
import requests

gw = requests.Session()                      # keeps the session cookie
api = "http://gpibpi.local:8080/api"
gw.post(f"{api}/login", json={"password": "..."}).raise_for_status()
job = gw.post(f"{api}/jobs/save", json={
    "name": "3456A drift", "kind": "script", "script": "builtin/dmm_logger.py",
    "params": {"meter": "HP 3456A", "instrument": "hp3456", "interval": 60},
    "start": True}).json()["id"]
```

### Jobs and scripts

| request | what |
|---|---|
| `GET /api/jobs` | `{"jobs": [...], "python", "pymeasure"}`: each job's settings plus `running`, `stopping`, `run` (current run id), `run_info` (its status), `progress`, `next_start`, `retries`, `retry_at`, `data_bytes` and, while running, `pid` |
| `GET /api/jobs/<job>/runs` | `{"runs": [...]}`: the job's runs, newest first, as in `run.json` |
| `GET /api/jobs/<job>/runs/<run>` | one run: `run.json` plus its `files` and `notes` |
| `GET /api/jobs/<job>/runs/<run>/data?offset=N&tail=M` | `data.csv` as `{"columns", "rows", "offset", "size", "notes"}`; numbers as numbers, text as strings (columns `*_raw` and `reply` always text), empty cells `null`. `offset=0` gives the header and the last `tail` rows (default 20000, at most 200000); pass the returned `offset` next time to get only the rows added since |
| `GET /api/jobs/<job>/runs/<run>/series?cols=a,b&from=T0&to=T1&max=N` | numeric columns between two times (Unix seconds, either may be left out) for plotting, as binary: a little-endian uint32 length of a JSON header (`columns`, `numeric` (the run's numeric columns), `n`, `k`, `rows`, `first`, `last`), the header, zero padding to a multiple of 8 bytes, then float64 little-endian arrays of `n` values: time, then each column (NaN for empty or non-numeric cells). With more than `max` rows (default 300000, at most 2000000) each value is the mean of `k` consecutive rows. Parsed runs stay in memory (the last 3), so later requests read only new rows |
| `GET /api/datasets` | imported CSV files: `{"datasets": [{"id", "name", "rows", "columns", "first", "last", ...}]}` |
| `POST /api/datasets/upload?name=lab` | import a CSV file: the file as the request body (up to 64 MB); returns `{"dataset": {...}}` |
| `GET /api/datasets/<id>/series?...` | like a run's `series` |
| `GET /api/datasets/<id>/data.csv` | the file as stored (a `time` column of Unix times first) |
| `POST /api/datasets/<id>/delete` | delete an imported file |
| `GET /api/jobs/<job>/runs/<run>/log` | `{"log": "..."}`: the end of `output.log` (last 64 kB) |
| `GET /api/jobs/<job>/runs/<run>/files` | `{"files": [{"name", "bytes"}]}` |
| `GET /api/jobs/<job>/runs/<run>/file/<name>` | download a file of the run, e.g. `data.csv` |
| `GET /api/jobs/<job>/runs/<run>/data.csv?since=T` | the data as plain CSV (header, no `#` lines), only rows with a time stamp ≥ `T` (Unix seconds); for plotting on a PC while the job runs |
| `GET /api/jobs/<job>/latest` | the current (or last) run's latest values: `row` (the last row) and `last` (per column, the last value with its time) |
| `GET /api/jobs/<job>/runs/<run>/notes` | `{"notes": [{"t", "text", "by"}]}` |
| `POST /api/jobs/<job>/runs/<run>/note` | `{"text": "lead swapped", "t": 1795900000}` (`t` optional: now); returns the notes |
| `POST /api/jobs/save` | create a job, or change one by giving its `id`; returns `{"id"}`. Fields below; `"start": true` also starts it |
| `POST /api/jobs/<job>/start` | start it, or arm it if it has a start time |
| `POST /api/jobs/<job>/stop` | stop the run and disarm the schedule |
| `POST /api/jobs/<job>/pause` | free the instruments but keep the run open |
| `POST /api/jobs/<job>/resume` | continue the paused run |
| `POST /api/jobs/<job>/delete` | delete the job and all its runs |
| `POST /api/jobs/<job>/runs/<run>/delete` | delete one run |
| `GET /api/scripts` | `{"scripts": [...], "python"}`: built-in scripts and yours, by reference (`builtin/dmm_logger.py`, `user/my.py`) |
| `GET /api/scripts/<builtin\|user>/<name>.py` | `{"ref", "source"}` |
| `GET /api/scripts/<builtin\|user>/<name>.py/describe` | the script's `kind` (`procedure` or `script`), `doc`, `parameters` (name, label, type, default, units, limits or choices) and `columns` |
| `POST /api/scripts/save` | `{"name": "my.py", "source": "..."}` saves a script of yours (refused on a syntax error); returns `{"ref"}` |
| `POST /api/scripts/delete` | `{"ref": "user/my.py"}`; refused while a job uses it |

Job fields for `/api/jobs/save` (only `name` is required; times are Unix
seconds, 0 means none):

| field | what |
|---|---|
| `id` | the job to change (8 hex digits); leave out for a new job |
| `name` | up to 60 characters |
| `kind` | `logger` (default) or `script` |
| `resource`, `query`, `setup` | logger: instrument (alias, `gpib0,16`, ...), query sent each time, command sent at each start |
| `interval_s`, `timeout_s` | logger: seconds between queries (0.2 to 86400, default 1) and reply timeout (0.1 to 120, default 5) |
| `expect` | logger: `len=N` or a regular expression the reply must match; otherwise the setup is sent again and the query repeated |
| `columns` | logger: names for the reply's numbers, in order (`t1, t2, t3, t4`); empty: the first number only, as `value` |
| `settle_target`, `settle_tol_pct`, `settle_count` | logger: before logging, wait for `settle_count` readings in a row within `settle_tol_pct` % (default 1) of `settle_target` (empty or 0 readings: no wait) |
| `script`, `params`, `procedure` | script: reference (`builtin/...` or `user/...`), parameter values `{name: value}`, Procedure class if the file has several |
| `start_at`, `stop_at` | start at a time; stop for good at a time |
| `repeat_s` | start a new run every so many seconds (0: once) |
| `stop_after_s` | time limit per run (0: until the script ends or Stop) |
| `on_boot` | after a gateway restart: `resume` (default, same run), `new` (new run) or `stop` |
| `on_error` | when a script fails: `retry` (default) or `stop` |
| `retry_delay_s`, `max_retries` | wait before a retry (1 to 86400, default 30) and retries in a row (default 10) |
| `exclusive` | true (default): the job has its instruments to itself while it runs |
| `local_at_end` | true: return the instruments it used to local when a run ends |
| `notes` | free text, up to 2000 characters |
| `start` | true: start (or arm) it after saving |

### Instruments and buses

| request | what |
|---|---|
| `GET /api/status` | everything the Dashboard shows: buses (adapter, port, firmware, instruments with activity, scan results), RS-232 instruments, clients, Pi health, recent events, and whether you are logged in |
| `GET /api/trace?since=N` | `{"rows": [...]}`: the Traffic page's operations after sequence number `N` (at most 500) |
| `GET /api/events` | the event log |
| `POST /api/io` | console: `{"resource": "k2000", "op": "query", "data": "*IDN?", "timeout_ms": 3000}`. `op` is `write`, `read`, `query`, `stb` (serial poll), `clear`, `trigger` or `local`; `data` takes `\n \r \t \xHH` escapes and gets a `\n` unless `"newline": false`. Returns `{"reply", "reply_hex", "stb", "ms"}`. Goes through the same queue and locks as a VXI-11 client |
| `POST /api/scan` | find the listening addresses on every bus (`++fndl`); returns `{"scan": {bus: {"addrs", "t", "error"}}}` |
| `POST /api/identify` | `{"resource": "gpib1,22", "cmd": "ID?"}`: send the identity query (default `*IDN?`) and store the answer; returns `{"idn"}` |
| `POST /api/instrument` | `{"resource": "gpib1,22", "aliases": "hp3456, dmm", "note": "..."}` sets aliases and note; `"forget": true` removes the instrument's entry |
| `POST /api/client/disconnect` | `{"id": N}`: drop a VXI-11 client (frees its locks); ids are in `/api/status` |

### Settings and system

| request | what |
|---|---|
| `GET /api/config` | the settings in effect: buses, RS-232 instruments, server, config and state file paths, and which values the web page overrides |
| `GET /api/ports` | the USB serial ports and what uses them |
| `POST /api/settings` | change settings: `{"server": {"fifo_hold_s", "log_level"}, "interface": {"gpib0": {"port", "baud", "ifc_on_open", "no_eoi", "no_eoi_tmo_ms", "auto_no_eoi"}}}`; any subset. Port and speed need a reopen |
| `POST /api/settings/reset` | `{"section": "server"}` or a bus or RS-232 name: back to the config file's values |
| `POST /api/adapter` | `{"bus": "gpib1", "action": "reopen"}`; also `ifc` (pulse IFC) and `store_name` (store the bus name in the adapter's EEPROM). RS-232 instruments: `reopen` |
| `POST /api/serial/save` | add or change an RS-232 instrument: `name` plus any of `port`, `baud`, `data_bits`, `parity`, `stop_bits`, `flow`, `write_termination`, `read_termination`, `stb_query`, `trigger_cmd`, `local_cmd`, `remote_cmd`, `clear_cmd`, `description`, `mode` (`query` or `listen`), `stale_s` |
| `POST /api/serial/delete` | `{"name": "..."}` |
| `POST /api/serial/probe` | `{"port": "/dev/...", "query": "*IDN?"}`: send the query at the common speeds and terminators (8N1) and report the settings that get an answer. Wrong speeds may make the instrument log framing errors |
| `GET /api/export` | download aliases, notes, settings changes and job definitions as a JSON file |
| `POST /api/import` | that file's content: restores it (jobs come back stopped) |
| `POST /api/restart` | restart the gateway (systemd starts it again) |
| `POST /api/login` | `{"password": "..."}`; sets the `gw_session` cookie |
| `POST /api/logout` | ends the session |
| `POST /api/password` | `{"new": "..."}` (at least 10 characters): set the password; changing it needs a session |

## Gateway queries (`inst0`)

| query | answer |
|---|---|
| `*IDN?` | `AR488-VXI11,Gateway,<host>,<version>` |
| `INTERFACES?` | `gpib0=<serial port>,gpib1=<serial port>` |
| `VERSIONS?` | AR488 firmware version of each adapter |
| `SERIAL?` | RS-232 instruments: `asrl0=<port>,19200 8N1` |
| `LISTENERS?` / `LISTENERS? gpib0` | addresses that acknowledge on the bus, e.g. `gpib0=16;gpib1=9,22`. This is a GPIB-level check, so it finds instruments that answer no queries (HP 3456A). All buses are scanned at once (~0.2 s). A bus with nothing powered on gives an empty list (`gpib2=`). An adapter on old firmware reports `UNSUPPORTED`. |
| `TRIGGER hp3456,hp3456a` | GPIB GET to each instrument, back to back on each bus, buses in parallel (RS-232: its trigger command). `OK`, or `ERROR: busy: ...` if a job has one of them |
| `LOCAL hp3456` / `LOCAL gpib1` | go to local (GTL) for instruments, or every instrument on a bus. pyvisa-py has no remote/local control over the network (`control_ren` gives `VI_ERROR_NSUP_OPER`), so send this instead |
| `OWNER? hp3456,hp3456a` | the job that has each instrument to itself, or `NONE` |

Tested through the gateway (PyVISA/pyvisa-py over the LAN, 2026-11-07, all
four in parallel as well):

| resource | instrument | notes |
|---|---|---|
| `gpib0,16` | Keithley 2000 | SCPI. 12 s averaged readings work. Read the latest value with `:FETCH?` (14 ms). `READ?` starts a new measurement: while the meter measures continuously (`:INIT:CONT ON`, its front-panel default) each `READ?` logs error -213 "Init ignored", and many of them overflow the error queue (-350). Send `:INIT:CONT OFF` first to use `READ?`. |
| `gpib1,9` | HP 3245A | `ID?`, `ERR?`. Sends no EOI by default, see below. |
| `gpib1,22` | HP 3456A | No queries: send e.g. `H F1 R1 T4`, then `T3` and read. ASCII and packed (`P1`) binary readings and serial poll work. |
| `gpib2,8` | Agilent 54624A | SCPI. 1000-byte binary waveform (`:WAV:DATA?`) in about 1 s. |

**HP 3245A:** it doesn't assert EOI unless told to. The gateway handles this
(`no_eoi = [9]` in the config) by ending its replies after 200 ms of silence,
so each query takes about 0.4 s. Send `END ON` once after power-up and its
replies end at normal speed. `no_eoi` can stay set either way.

## How it works

* The serial ports stay open the whole time. Opening one resets the Arduino, so
  per-connection bridges like ser2net would lose state on every connect.
* Adapter setup: `++mode 1`, `++auto 0`, `++eos 3` (data is passed through
  as-is, so the client's own `\n` terminator is used), `++eoi 1`, `++eot_enable 1`,
  `++eot_char 4`, and `++eot_escape 1` where the firmware has it. Every read is
  `++read eoi`, and the 0x04 byte the adapter appends on EOI marks the end of
  the response. With `++eot_escape 1`, data bytes 0x04 and 0x10 arrive as
  0x10 + byte, so an unescaped 0x04 is always the end.
* The serial speed is found when an adapter is opened: 500000 baud is tried
  first, then 115200. Changing speed on an open port doesn't reset the
  Arduino.
* Data bytes LF/CR/ESC/`+` are ESC-escaped, so binary writes are safe. Writes
  go out in 110-byte lines, two per confirmation round trip (gpibpi2's 256-byte
  input buffer), or in 48-byte lines, one per round trip (stock 64-byte
  buffer). EOI is asserted only on the last byte, when the client sets END.
* If a client's read times out while the adapter is still waiting inside its
  own `++read` (which can't be interrupted), the next operation on that bus
  first waits for the adapter to finish (at most 3 s) instead of failing.
* **Several clients at once.** Each bus has its own lock, so instruments on
  different adapters are used fully in parallel: a slow measurement on gpib1
  doesn't delay gpib0 (tested: gpib0 `*IDN?` in 0.04 s while gpib1 waits on a
  read). This holds whether the client opens one TCP connection per instrument
  (pyvisa-py, python-vxi11) or puts several instruments on one connection (VISA
  libraries may do this). Instruments on the *same* adapter take turns, one
  GPIB transfer at a time. VXI-11 `lock()`/`unlock()` work per instrument.
* **Service requests (SRQ).** A client that enables SRQ events on an
  instrument (`device_enable_srq` over its interrupt channel: NI-VISA and
  Keysight VISA `viEnableEvent(VI_EVENT_SERVICE_REQ)`, PyVISA's
  `wait_for_srq()` with those libraries, LabVIEW *Wait for RQS*) is told when
  the instrument requests service. The AR488 can't interrupt the Pi, so while
  any client waits for SRQ on a bus, the gateway checks that bus's SRQ line
  (`++srq`) every `srq_poll_ms`. When it is asserted, the gateway serial-polls
  the instruments clients wait on first, then the other known ones on the bus,
  until the line is released, and signals the clients of each instrument whose
  status byte has RQS (bit 6). Serial polling clears RQS on the instrument, so
  the gateway keeps that status byte and hands it to the next serial poll
  (`read_stb`) of the instrument, as NI's autopoll does; a device clear drops it.
  An SRQ from an instrument nobody waits for is kept the same way and logged.
  pyvisa-py doesn't implement VXI-11 SRQ events: with it, poll `read_stb()`.
  Example (NI-VISA or Keysight VISA), a 488.2 instrument signalling "message
  available":
  ```python
  dev.write("*CLS; *SRE 16")       # SRQ when a reply is ready (MAV)
  dev.write("*IDN?")
  dev.wait_for_srq(timeout=5000)
  print(dev.read_stb(), dev.read())
  ```
* **FIFO per instrument.** When several clients use the same instrument, a
  client that writes gets the instrument's turn and keeps it until it has read
  its whole answer (or its read times out). The others wait in the order they
  arrived, up to their own VISA timeout. A turn also ends after `fifo_hold_s`
  (default 1 s) without activity, for clients that send a command and read
  nothing back, and a client that keeps writing while others wait goes to the
  back of the queue after `fifo_hold_s`. Turns are per instrument, so other
  instruments on the same bus are only delayed by actual bus traffic. Set
  `fifo_hold_s = 0` under `[server]` to turn this off.
  Tested 2026-11-10 without locks: four clients on the Keithley 2000 (60/60
  answers correct; the gateway before this change got 0/5 right), two clients
  each on the scope (1000-byte waveforms + `*IDN?`) and on the 3245A, all at
  the same time.
* If an adapter is unplugged, accesses to that bus fail with an I/O error. The
  first access after it is plugged back in (into any socket) finds it again by
  name and reopens it, which takes about 5 s. Only ports no other bus is using are
  probed, because opening a port resets its Arduino. Other buses keep working
  throughout (tested 2026-11-07 by detaching and re-attaching the USB device).
* After opening an adapter, each setup command is confirmed before the next is
  sent. If a write's confirmation ever comes back wrong, the gateway forgets the
  adapter's cached state and returns an I/O error rather than risk sending to
  the wrong address.
* VXI-11 ops → AR488: write/read, `read_stb` → `++spoll`, `clear` → `++clr`,
  `trigger` → `++trg`, `local` → `++loc`.

### Limitations

* **Several clients on the same instrument** don't need VISA locks for
  plain query/answer use: the FIFO (see "How it works") gives every answer to
  the client that asked. A client that only sends commands (no read) holds the
  instrument for `fifo_hold_s` (1 s) after each one, so while it keeps sending,
  other clients' queries on that instrument take about 1 s each. A client that
  writes a query and waits longer than `fifo_hold_s` before reading can still
  have its answer taken by another client. For multi-step sequences that must
  not be interleaved (configure, then measure), use VISA locks
  (`inst.lock_excl()` / `unlock()`). pyvisa-py never asks the server to wait
  for a lock, so with pyvisa-py `lock_excl()` fails at once while another
  client holds it: retry it in a loop. NI-VISA waits up to its lock timeout.
* Serial poll of the HP 3456A only works with AR488 0.53. Firmware 0.51.15
  never answered `++spoll` for it.
* The adapter has no serial flow control. The gateway therefore never sends
  more than fits in its input buffer before an `++addr` round trip confirms
  it. A 999-byte write takes about 0.17 s with gpibpi2.
* Transfer speed is about 16 kB/s (61 µs per byte) with gpibpi2 at 500000
  baud. That is the firmware's per-byte GPIB handshake loop or the
  instrument, not the serial link. It was about 10 kB/s at 115200.
* Instruments that send no EOI (`no_eoi`, or detected automatically: the first
  read then takes ~3 s) have their replies ended by 200 ms of silence. A binary
  reply that pauses longer than that mid-transfer would be cut short.
* SRQ is noticed by checking the bus's SRQ line every `srq_poll_ms` (100 ms),
  so an event arrives up to that much later than on a real GPIB card, and the
  check costs one short adapter exchange per interval while a client waits for
  SRQ on that bus. RS-232 instruments and `inst0` have no SRQ.
* Reads end on EOI, or on silence for `no_eoi` instruments. The VISA
  termchar-on-read setting is ignored.
* Firmware read timeout is capped at 3 s per wait (0.51.15's limit; 0.53 allows more). The gateway re-issues `++read`
  until the client's VISA timeout expires, so long measurements still work.
* The FTDI adapter's device node belongs to group `plugdev` (udev rules from
  openocd/flashrom), so the service runs with `SupplementaryGroups=plugdev`.
* With firmware other than gpibpi2 (no `++eot_escape`), binary responses
  containing byte 0x04 followed by a pause of more than 20 ms could be cut
  short. In practice the adapter streams continuously.
* Needs Python ≤ 3.12 (`xdrlib`). Bookworm's system Python 3.11 is fine.

### Library patches (in `vxi11_server/instrument_server.py`)

1. `DeviceLock` rewritten: two clients using the same instrument no longer get
   spurious "locked by another link" errors, and `WAITLOCK` really waits.
2. `device_remote` crashed (`lock.is_open` doesn't exist).
3. If a client drops its TCP connection without `destroy_link`, its links and
   locks are released.
4. Write chunk limit raised from 1 kB to 16 kB.
5. One TCP connection can carry several links. The original kept only the
   newest, so a client with two instruments on one connection got "invalid
   link identifier" on the first. Calls for different links on one connection
   also run in parallel (replies matched by RPC xid), while calls for the same
   link keep their order. A `create_link` whose lock request fails no longer
   leaks the link.
6. A `device_close()` hook is called on a device when its link is destroyed or
   its client drops off (frees the client's FIFO turn).
7. For the web interface: a registry of open client connections (address,
   links, activity) with a `disconnect()`, and each link's device knows its
   client address.
8. `ACCESS_CHECK`: an optional address check on every new TCP connection
   (core and abort channel), used for `[security] allow`.
9. The interrupt channel (`create_intr_chan`) belongs to the client connection,
   shared by all its links, instead of the newest link: destroying one link no
   longer cuts the others' SRQs. It connects back only to the client's own
   address (not the one in the request, wrong behind NAT and a way to make the
   gateway connect elsewhere), with a 5 s connect timeout, and is thread-safe.

## Client examples

```python
import pyvisa
rm = pyvisa.ResourceManager()          # NI/Keysight VISA, or ResourceManager("@py")
dmm = rm.open_resource("TCPIP::192.168.1.187::gpib0,16::INSTR")
print(dmm.query("*IDN?"))
print(dmm.query(":FETCH?"))
```

```
python3 tests/hw_tests.py                            # bench tests (on the Pi); SKIPs instruments that are off
python3 tests/hw_tests.py fifo binary                # selected tests
python3 test_client.py 192.168.1.187                 # gateway + gpib0,16 *IDN?
python3 test_client.py 192.168.1.187 --scan gpib1    # find instruments on bus 1
```

**Finding the gateway on the network.** Two ways, both without knowing its
address:

* *VXI-11 broadcast* (portmapper on UDP 111, answered by rpcbind): NI MAX
  *Find Network Devices*, Keysight Connection Expert, `lxi discover` and
  pyvisa-py's `list_resources()` find `TCPIP::<pi-ip>::INSTR` (the gateway,
  `inst0`).
* *mDNS / DNS-SD*: `install.sh` writes `/etc/avahi/services/ar488-vxi11.service`
  (from `avahi/`), so avahi-daemon announces "GPIB gateway on <hostname>" as
  `_vxi-11._tcp` (port 111), `_lxi._tcp` and `_http._tcp` (the web page's port,
  left out when the page is off). Tools that browse mDNS list it by name with
  its web page; pyvisa-py does too once `zeroconf` is installed. Run
  `install.sh` again after changing the web port. `NO_MDNS=1 ./install.sh`
  removes the announcement.

Both find the gateway, not the instruments behind it: VISA tools build
`TCPIP::<host>::INSTR` from an announcement, so one per instrument would only
list the gateway again under other names. Open an instrument by its alias
(`TCPIP::gpibpi.local::k2000::INSTR`); `inst0` lists the buses
(`*DEVICE_LIST?`) and the web page the instruments. There is no LXI
identification page (`/lxi/identification`): LXI tools look for it on port 80.

**Remote access.** Never forward the gateway's ports (111, the VXI-11 ports,
the web port) to the internet: VXI-11 has no password and no encryption. Use a
VPN, which puts the remote computer on the LAN virtually. On this Pi that is
Tailscale (free Personal plan for non-commercial use), installed from
Tailscale's signed apt repository:

```
# Pi (done once)
curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.noarmor.gpg | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.tailscale-keyring.list | sudo tee /etc/apt/sources.list.d/tailscale.list
sudo apt-get update && sudo apt-get install -y tailscale
sudo tailscale up --hostname=gpibpi      # prints a sign-in link
```

Then, in the Tailscale admin console, turn off key expiry for the Pi (or it
drops off after about 180 days), and install Tailscale on the computers you
work from, signed in to the same account. From those, everything works as on
the LAN, by the Pi's Tailscale address (`tailscale ip -4` on the Pi) or name:
`TCPIP::gpibpi::k2000::INSTR`, the web page at `http://gpibpi:8080/`, SRQ
(the interrupt channel connects back to the computer's Tailscale address; its
firewall must allow that). The full MagicDNS name (`gpibpi.<tailnet>.ts.net`)
must be listed in `[web] allowed_hosts` for the web page. With an address
allowlist, add Tailscale's range:
`[security] allow = ["192.168.1.0/24", "100.64.0.0/10"]`. Each VISA call is a
round trip across the internet (tens of ms), so run tight measurement loops as
jobs on the Pi and watch them remotely.

Firewall note: VXI-11 uses portmapper TCP/UDP 111 plus two dynamic TCP ports.
No firewall is active on this Pi.

**Connection reliability.** If the first open after a long idle spell fails
(`VI_ERROR_RSRC_NFOUND` though the Pi answers), retry it or pass a longer
`open_timeout` (ms) to `open_resource`. Outages of a few minutes where every
open fails are usually the Pi rebooting: check `journalctl --list-boots`. On
this Pi the Wi-Fi watchdog (`/usr/local/sbin/wifi-watchdog.sh`) reboots it
when the mt7921u Wi-Fi adapter hangs; Ethernet avoids that. Jobs on the Pi
continue their runs after such a reboot.
