"""Web interface for the AR488 VXI-11 gateway: monitoring, configuration and tools.

Runs inside the gateway process (so it sees live queues, locks and clients) on a
plain http.server; the page is web/index.html, everything else is a JSON API.

The overview is open to the LAN (or to [security] allow); the command trace,
the settings export and user script sources need a login, and so does
everything with [web] login_to_view = true. Anything that changes state
(settings, console, jobs, adapter actions) needs the password set on the
Settings page. Requests must name this Pi in Host (an IP address, its hostname,
hostname.local or [web] allowed_hosts) and POSTs must come from this page
(Origin), which stops DNS-rebinding and cross-site requests.
Changes made here are stored in <state_dir>/state.json on top of the .toml file.
"""
import collections
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import datasets
import jobs
import series

log = logging.getLogger("webui")

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
SESSION_S = 12 * 3600
PBKDF2_ITER = 120_000
MAX_BODY = 1 << 20
MIN_PW = 10                     # new passwords; older shorter ones keep working
LOCK_N, LOCK_WINDOW_S = 5, 600  # this many wrong passwords from one address ...
GLOBAL_N, GLOBAL_WINDOW_S = 20, 60  # ... or from everyone together: logins wait
ALIAS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

GW = None                       # the gateway module (ar488_vxi11 running as __main__)
STATE = None
CONFIG_PATH = None
SCAN = {}                       # bus -> {"addrs": [...], "t": time, "error": str}
SESSIONS = {}                   # token -> expiry
SESSIONS_LOCK = threading.Lock()
FAILS = {}                      # ip -> deque of wrong-password times
FAILS_ALL = collections.deque()
FAILS_LOCK = threading.Lock()
ALLOWED_HOSTS = set()           # [web] allowed_hosts, besides IPs and this Pi's names
LOGIN_TO_VIEW = False           # [web] login_to_view
_neg_ids = iter(range(-1, -(1 << 40), -1))
LABELS = {}                     # negative link id -> label (console, logger jobs)


# ---- persistent state --------------------------------------------------------
class State:
    """JSON file with aliases, instrument notes, setting overrides, jobs and
    the web password hash."""

    def __init__(self, state_dir=None):
        dirs = [state_dir] if state_dir else []
        dirs += [os.environ.get("STATE_DIRECTORY", "").split(":")[0] or "/var/lib/ar488-vxi11",
                 os.path.expanduser("~/.local/state/ar488-vxi11")]
        self.dir = None
        for d in dirs:
            if not d:
                continue
            try:
                os.makedirs(d, exist_ok=True)
                test = os.path.join(d, ".w")
                open(test, "w").close()
                os.remove(test)
                self.dir = d
                break
            except OSError:
                continue
        if self.dir is None:
            raise RuntimeError("no writable state directory")
        self.path = os.path.join(self.dir, "state.json")
        self.lock = threading.RLock()
        self.data = {}
        try:
            with open(self.path) as f:
                self.data = json.load(f)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.error("can't read %s (%s), starting with empty web state", self.path, e)
        for k, v in (("aliases", {}), ("instruments", {}), ("overrides", {}),
                     ("logger", []), ("jobs", []), ("web", {}), ("serial", {})):
            self.data.setdefault(k, v)

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            # owner-only: it holds the web password hash
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(self.data, f, indent=1, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)

    def aliases(self):
        return dict(self.data["aliases"])

    def apply_serial(self, toml_cfgs):
        """[[serial]] entries from the config file with web overrides, plus serial
        instruments added on the web page."""
        ov = self.data["overrides"].get("serial", {})
        out = []
        for c in toml_cfgs:
            name = str(c.get("name", "")).lower()
            out.append({**c, "name": name, **ov.get(name, {})})
        names = {c["name"] for c in out}
        for name, c in sorted(self.data["serial"].items()):
            if name not in names:
                out.append({**c, "name": name})
        return out

    def apply_overrides(self, server_cfg, ifaces):
        ov = self.data["overrides"]
        server_cfg = {**server_cfg, **ov.get("server", {})}
        out = []
        for i in ifaces:
            o = ov.get("interface", {}).get(i["name"].lower(), {})
            out.append({**i, **o})
        return server_cfg, out


# ---- authentication ----------------------------------------------------------
def has_password():
    return bool(STATE.data["web"].get("pw"))


def set_password(pw):
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ITER)
    with STATE.lock:
        STATE.data["web"]["pw"] = {"salt": salt.hex(), "hash": h.hex(), "iter": PBKDF2_ITER}
        STATE.save()
    with SESSIONS_LOCK:
        SESSIONS.clear()


def check_password(pw):
    p = STATE.data["web"].get("pw")
    if not p:
        return False
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(p["salt"]), p["iter"])
    return hmac.compare_digest(h.hex(), p["hash"])


def login_wait(ip):
    """Seconds until this address may try a password again (0: now)."""
    now = time.time()
    with FAILS_LOCK:
        while FAILS_ALL and FAILS_ALL[0] < now - GLOBAL_WINDOW_S:
            FAILS_ALL.popleft()
        for k in list(FAILS):
            d = FAILS[k]
            while d and d[0] < now - LOCK_WINDOW_S:
                d.popleft()
            if not d:
                del FAILS[k]
        d = FAILS.get(ip, ())
        wait = d[-LOCK_N] + LOCK_WINDOW_S - now if len(d) >= LOCK_N else 0
        if len(FAILS_ALL) >= GLOBAL_N:
            wait = max(wait, FAILS_ALL[-GLOBAL_N] + GLOBAL_WINDOW_S - now)
        return max(0, wait)


def login_failed(ip):
    now = time.time()
    with FAILS_LOCK:
        d = FAILS.setdefault(ip, collections.deque(maxlen=LOCK_N))
        d.append(now)
        FAILS_ALL.append(now)
        n = len(d)
    if n >= LOCK_N:
        log.warning("web login: %d wrong passwords from %s, it must wait %d min", n, ip, LOCK_WINDOW_S // 60)


def login_ok(ip):
    with FAILS_LOCK:
        FAILS.pop(ip, None)


def configure(web_cfg):
    """[web] options that are only read at start."""
    global LOGIN_TO_VIEW
    hosts = web_cfg.get("allowed_hosts", [])
    ALLOWED_HOSTS.clear()
    ALLOWED_HOSTS.update(str(h).strip().lower().rstrip(".") for h in ([hosts] if isinstance(hosts, str) else hosts))
    LOGIN_TO_VIEW = bool(web_cfg.get("login_to_view", False))


def host_ok(host):
    """Host header names this Pi: any IP literal (DNS rebinding needs a name),
    its hostname, hostname.local, localhost or [web] allowed_hosts."""
    if not host:
        return True                 # HTTP/1.0 tools; browsers always send it
    h = host.strip().lower()
    if h.startswith("["):
        h = h[1:h.find("]")] if "]" in h else h[1:]
    elif h.count(":") == 1:
        h = h.rsplit(":", 1)[0]
    h = h.rstrip(".")
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    node = os.uname().nodename.lower()
    return h in {"localhost", node, node + ".local"} or h in ALLOWED_HOSTS


def new_session():
    tok = secrets.token_urlsafe(24)
    with SESSIONS_LOCK:
        now = time.time()
        for k in [k for k, exp in SESSIONS.items() if exp < now]:
            del SESSIONS[k]
        SESSIONS[tok] = now + SESSION_S
    return tok


def session_ok(tok):
    with SESSIONS_LOCK:
        exp = SESSIONS.get(tok)
        return bool(exp and exp > time.time())


# ---- Pi health ---------------------------------------------------------------
class Health(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="health")
        self.temp = None
        self.undervoltage_now = False
        self.uv_events = collections.deque(maxlen=2000)   # start times of undervoltage
        self.throttled = None
        self.cpu = 0.0
        self.uv_path = None
        for d in sorted(os.listdir("/sys/class/hwmon")) if os.path.isdir("/sys/class/hwmon") else []:
            try:
                if open(f"/sys/class/hwmon/{d}/name").read().strip() == "rpi_volt":
                    self.uv_path = f"/sys/class/hwmon/{d}/in0_lcrit_alarm"
            except OSError:
                pass

    def run(self):
        last_cpu = sum(os.times()[:2])
        last_t = time.monotonic()
        n = 0
        while True:
            time.sleep(1)
            n += 1
            try:
                self.temp = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
            except (OSError, ValueError):
                pass
            if self.uv_path:
                try:
                    uv = open(self.uv_path).read().strip() == "1"
                    if uv and not self.undervoltage_now:
                        self.uv_events.append(time.time())
                    self.undervoltage_now = uv
                except OSError:
                    pass
            now, cpu = time.monotonic(), sum(os.times()[:2])
            self.cpu = 100 * (cpu - last_cpu) / max(now - last_t, 1e-3)
            last_cpu, last_t = cpu, now
            if n % 10 == 1:
                try:
                    out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                                         text=True, timeout=3).stdout
                    m = re.search(r"0x[0-9a-fA-F]+", out)
                    self.throttled = int(m.group(0), 16) if m else None
                except (OSError, subprocess.SubprocessError):
                    self.throttled = None

    def snapshot(self):
        now = time.time()
        t = self.throttled
        load = os.getloadavg()
        try:
            rss = int(re.search(r"VmRSS:\s+(\d+)", open("/proc/self/status").read()).group(1)) // 1024
        except (OSError, AttributeError):
            rss = None
        return {
            "temp": self.temp, "cpu": round(self.cpu, 1), "load": [round(x, 2) for x in load],
            "rss_mb": rss,
            "undervoltage_now": self.undervoltage_now or bool(t is not None and t & 0x1),
            "undervoltage_since_boot": bool(t is not None and t & 0x10000),
            "throttled_now": bool(t is not None and t & 0x4),
            "throttled_since_boot": bool(t is not None and t & 0x40000),
            "throttled_raw": None if t is None else hex(t),
            "uv_last_hour": sum(1 for x in self.uv_events if now - x < 3600),
            "uv_last_day": sum(1 for x in self.uv_events if now - x < 86400),
            "uv_since_start": len(self.uv_events),
            "uv_sensor": bool(self.uv_path),
        }


HEALTH = Health()


# ---- talking to instruments from the web (console, identify, logger jobs) -----
def registry():
    return GW.IS.Vxi11Server._device_registry


def make_device(resource, label):
    """A link-like device for internal use. It shares the instrument's FIFO turn
    and VXI-11 lock with the real clients, under a negative link id."""
    reg = registry()
    key = reg.resolve(resource)
    dev = reg.factory(key)
    dev.client_label = label
    dev.link_id = next(_neg_ids)
    LABELS[dev.link_id] = label
    dev.device_init()
    return key, dev


def err_text(code):
    V = GW.V
    return {V.ERR_IO_TIMEOUT: "timeout", V.ERR_IO_ERROR: "I/O error (see events)",
            V.ERR_DEVICE_LOCKED_BY_ANOTHER_LINK: "locked by another client",
            V.ERR_OPERATION_NOT_SUPPORTED: "not supported"}.get(code, f"VXI-11 error {code}")


class IOError_(Exception):
    pass


def dev_io(dev, op, data=b"", timeout_ms=3000):
    """Run one console operation through the same path as a VXI-11 client.
    Returns (reply bytes or None, stb or None)."""
    V = GW.V
    owner = GW.owner_of(dev.device_name)
    if owner and owner != dev.client:
        raise IOError_(f"busy: in use by {owner}")
    with dev.lock(dev.link_id, 0, 0) as err:
        if err != V.ERR_NO_ERROR:
            raise IOError_(err_text(err))
        if op in ("write", "query"):
            e = dev.device_write(data, V.OP_FLAG_END, timeout_ms)
            if e != V.ERR_NO_ERROR:
                raise IOError_(err_text(e))
            if op == "write":
                return None, None
        if op in ("read", "query"):
            out = bytearray()
            while True:
                e, reason, chunk = dev.device_read(1 << 20, 0, 0, timeout_ms)
                if e != V.ERR_NO_ERROR:
                    raise IOError_(err_text(e))
                out += chunk
                if reason & GW.Vxi11.ReadRespReason.END or not chunk:
                    return bytes(out), None
        if op == "stb":
            e, stb = dev.device_readstb(0, timeout_ms)
            if e != V.ERR_NO_ERROR:
                raise IOError_(err_text(e))
            return None, stb
        fn = {"clear": dev.device_clear, "trigger": dev.device_trigger, "local": dev.device_local}.get(op)
        if not fn:
            raise IOError_(f"unknown operation {op}")
        e = fn(0, timeout_ms)
        if e != V.ERR_NO_ERROR:
            raise IOError_(err_text(e))
        return None, None


CONSOLE = {}                    # canonical name -> device
CONSOLE_LOCK = threading.Lock()


def console_device(resource):
    key = registry().resolve(resource)
    with CONSOLE_LOCK:
        if key not in CONSOLE:
            CONSOLE[key] = make_device(key, "web console")[1]
        return CONSOLE[key]


def unescape(s):
    """Console/logger text: \\n \\r \\t \\xHH \\\\ escapes -> bytes."""
    out = bytearray()
    i = 0
    b = s.encode("latin-1", "replace")
    while i < len(b):
        c = b[i]
        if c == 0x5C and i + 1 < len(b):
            n = chr(b[i + 1])
            if n in "nrt\\":
                out.append({"n": 10, "r": 13, "t": 9, "\\": 92}[n])
                i += 2
                continue
            if n == "x" and i + 3 < len(b) + 0 and re.fullmatch(rb"[0-9a-fA-F]{2}", b[i + 2:i + 4]):
                out.append(int(b[i + 2:i + 4], 16))
                i += 4
                continue
        out.append(c)
        i += 1
    return bytes(out)


# ---- status ------------------------------------------------------------------
def rate(st):
    now = time.time()
    return round(sum(1 for t in st["recent"] if now - t < 10) / 10, 1)


def lock_holders():
    """canonical name -> client label of whoever holds its VXI-11 lock."""
    IS = GW.IS
    reg = registry()
    out = {}
    with IS.CONNECTIONS_LOCK:
        conns = list(IS.CONNECTIONS.values())
    link_client = {}
    for c in conns:
        for lid in list(c.links):
            link_client[lid] = c.client_address[0]
    for key, item in list(reg._registry.items()):
        lid = getattr(item.lock, "lock_id", 0)
        if lid:
            out[key] = link_client.get(lid) or LABELS.get(lid, f"link {lid}")
    return out


def instruments_on(bus):
    addrs = set(SCAN.get(bus, {}).get("addrs", []))
    for key in list(GW.STATS) + list(STATE.data["instruments"]) + list(STATE.data["aliases"].values()):
        b, _, a = key.partition(",")
        if b == bus and a.isdigit():
            addrs.add(int(a))
    return sorted(addrs)


def inst_info(key, holders, aliases_by_key):
    st = GW.STATS.get(key)
    info = STATE.data["instruments"].get(key, {})
    turn = GW.TURNS.get(key)
    owner = waiting = None
    if turn:
        with turn.cond:
            owner = turn.owner.client if turn.owner is not None else None
            waiting = len(turn.waiters)
    return {
        "key": key, "aliases": sorted(aliases_by_key.get(key, [])),
        "idn": info.get("idn", ""), "note": info.get("note", ""),
        "ops": st["ops"] if st else 0, "errors": st["errors"] if st else 0,
        "rate": rate(st) if st else 0, "last": st["last"] if st else None,
        "last_client": st["last_client"] if st else "",
        "last_error": st["last_error"] if st else "",
        "bytes_in": st["bytes_in"] if st else 0, "bytes_out": st["bytes_out"] if st else 0,
        "turn_owner": owner, "waiting": waiting or 0, "locked_by": holders.get(key),
        "srq": GW.srq_waiting(key) if hasattr(GW, "srq_waiting") else 0,
    }


def serial_status(holders, aliases_by_key):
    out, now = [], time.time()
    for name, si in sorted(GW.SERIALS.items()):
        out.append({**inst_info(name, holders, aliases_by_key),
                    "name": name, "state": "ready" if si.ser is not None else "not connected",
                    "port": si.port, "present": os.path.exists(si.port),
                    "settings": si.settings_text, "description": si.description,
                    "origin": "web" if name in STATE.data["serial"] else "config file",
                    "opens": si.opens, "serial_errors": si.serial_errors,
                    "last_error": si.last_error, "busy": si.lock.locked(),
                    "stb": bool(si.stb_query), "mode": si.mode,
                    "values": {k: [si.value_text(k, now), round(now - si.values[k][1], 1)]
                               for k in si.keys()} if si.mode == "listen" else None,
                    "lines": si.lines})
    return out


def status():
    holders = lock_holders()
    aliases_by_key = collections.defaultdict(list)
    for al, key in STATE.data["aliases"].items():
        aliases_by_key[key].append(al)
    buses = []
    for name, a in sorted(GW.ADAPTERS.items()):
        insts = []
        scan = SCAN.get(name, {})
        for addr in instruments_on(name):
            key = f"{name},{addr}"
            insts.append({**inst_info(key, holders, aliases_by_key), "addr": addr,
                          "listening": addr in scan.get("addrs", []) if scan else None,
                          "no_eoi": addr in a.no_eoi})
        ser = a.ser
        buses.append({
            "name": name, "state": "ready" if ser is not None else "not connected",
            "port": a.current_port or a.port, "pinned": bool(a.port),
            "version": a.version, "baud": ser.baudrate if ser is not None else a.baud,
            "eot_esc": a.eot_esc, "rxbuf": a.rxbuf, "opens": a.opens,
            "serial_errors": a.serial_errors, "last_error": a.last_error,
            "opened_at": a.opened_at or None, "busy": a.lock.locked(),
            "scan_t": scan.get("t"), "scan_error": scan.get("error", ""),
            "instruments": insts,
        })
    return {
        "host": os.uname().nodename, "version": GW.VERSION, "started": GW.STARTED_AT,
        "now": time.time(), "buses": buses, "serial": serial_status(holders, aliases_by_key),
        "clients": clients(),
        "health": HEALTH.snapshot(), "events": list(GW.EVENTS)[-8:],
        "fifo_hold_s": GW.FIFO_HOLD_S,
    }


def clients():
    IS = GW.IS
    with IS.CONNECTIONS_LOCK:
        conns = list(IS.CONNECTIONS.values())
    out = []
    for c in conns:
        links = []
        for lid, dev in list(c.links.items()):
            links.append({"link": lid, "device": dev.device_name,
                          "locked": getattr(dev.lock, "lock_id", 0) == lid,
                          "srq": bool(getattr(dev, "srq_enabled", False))})
        ip = c.client_address[0]
        if ip.startswith("127.") and not hasattr(c, "gw_label"):
            c.gw_label = jobs.label_for_port(c.client_address[1])
        out.append({"id": c.conn_id, "ip": getattr(c, "gw_label", None) or ip, "port": c.client_address[1],
                    "connected_at": c.connected_at, "last_activity": c.last_activity,
                    "calls": c.calls, "links": links, "internal": False})
    with jobs.LOCK:
        live = [(jobs.cfg_of(jid), rt.runner) for jid, rt in jobs.RT.items()
                if isinstance(rt.runner, jobs.LoggerRunner) and rt.runner.alive()]
    for c, r in live:
        out.append({"id": None, "ip": f"job: {c['name']}", "port": None,
                    "connected_at": r.started_at, "last_activity": r.last_at or r.started_at,
                    "calls": r.count, "links": [{"link": None, "device": c["resource"], "locked": False}],
                    "internal": True})
    return out


# ---- configuration -----------------------------------------------------------
IFACE_KEYS = {"port": str, "baud": int, "ifc_on_open": bool, "no_eoi": list,
              "no_eoi_tmo_ms": int, "auto_no_eoi": bool}


def effective_config():
    ov = STATE.data["overrides"]
    ifaces = []
    for name, a in sorted(GW.ADAPTERS.items()):
        ifaces.append({"name": name, "port": a.port or "", "baud": a.baud or 0,
                       "ifc_on_open": a.ifc_on_open, "no_eoi": sorted(a.no_eoi),
                       "no_eoi_tmo_ms": a.no_eoi_tmo_ms, "auto_no_eoi": a.auto_no_eoi,
                       "overridden": sorted(ov.get("interface", {}).get(name, {}))})
    serials = []
    for name, si in sorted(GW.SERIALS.items()):
        serials.append({"name": name, **si.config(),
                        "origin": "web" if name in STATE.data["serial"] else "config file",
                        "overridden": sorted(ov.get("serial", {}).get(name, {}))})
    return {
        "config_file": CONFIG_PATH, "state_file": STATE.path, "serial": serials,
        "server": {"fifo_hold_s": GW.FIFO_HOLD_S,
                   "log_level": logging.getLevelName(logging.getLogger().level),
                   "overridden": sorted(ov.get("server", {}))},
        "interfaces": ifaces,
    }


def apply_settings(body):
    """Validate, apply live where possible, store as overrides. Returns notes."""
    notes = []
    ov = STATE.data["overrides"]
    srv = body.get("server") or {}
    new_srv = {}
    if "fifo_hold_s" in srv:
        v = float(srv["fifo_hold_s"])
        if not 0 <= v <= 60:
            raise ValueError("fifo_hold_s must be 0 to 60")
        GW.FIFO_HOLD_S = v
        new_srv["fifo_hold_s"] = v
    if "log_level" in srv:
        lv = str(srv["log_level"]).upper()
        if lv not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError("log_level must be DEBUG, INFO, WARNING or ERROR")
        logging.getLogger().setLevel(lv)
        new_srv["log_level"] = lv
    reopen = []
    new_if = {}
    for name, vals in (body.get("interface") or {}).items():
        a = GW.ADAPTERS.get(name)
        if not a:
            raise ValueError(f"no bus {name}")
        o = {}
        for k, v in vals.items():
            if k not in IFACE_KEYS:
                raise ValueError(f"unknown setting {k}")
            if k == "no_eoi":
                v = sorted({int(x) for x in v})
                if any(not 0 <= x <= 30 for x in v):
                    raise ValueError("no_eoi addresses must be 0 to 30")
                a.no_eoi = set(v)
            elif k == "no_eoi_tmo_ms":
                v = int(v)
                if not 20 <= v <= 3000:
                    raise ValueError("no_eoi_tmo_ms must be 20 to 3000")
                a.no_eoi_tmo_ms = v
                a._tmo = None
            elif k == "auto_no_eoi":
                a.auto_no_eoi = v = bool(v)
            elif k == "ifc_on_open":
                a.ifc_on_open = v = bool(v)
            elif k == "baud":
                v = int(v or 0)
                if v not in (0, 115200, 500000):
                    raise ValueError("baud must be automatic, 115200 or 500000")
                if (a.baud or 0) != v:
                    reopen.append(name)
                a.baud = v or None
            elif k == "port":
                v = str(v or "").strip()
                if v and not v.startswith("/dev/"):
                    raise ValueError("port must be a /dev/... path or empty")
                if (a.port or "") != v:
                    reopen.append(name)
                a.port = v or None
            o[k] = v
        new_if[name] = o
    with STATE.lock:
        ov.setdefault("server", {}).update(new_srv)
        for name, o in new_if.items():
            ov.setdefault("interface", {}).setdefault(name, {}).update(o)
        STATE.save()
    if reopen:
        notes.append("Port or speed changed: reopen " + ", ".join(sorted(set(reopen))) + " to use it")
    return notes


def reset_overrides(section):
    with STATE.lock:
        ov = STATE.data["overrides"]
        if section == "server":
            ov.pop("server", None)
        elif section in GW.SERIALS:
            ov.get("serial", {}).pop(section, None)
        else:
            ov.get("interface", {}).pop(section, None)
        STATE.save()
    return ["Overrides removed. The values from the config file apply after a restart"]


def list_ports():
    """USB serial ports with what uses them."""
    used = {}
    for n, a in GW.ADAPTERS.items():
        if a.current_port:
            used[os.path.realpath(a.current_port)] = f"AR488 {n}"
    for n, si in GW.SERIALS.items():
        used[os.path.realpath(si.port)] = f"RS-232 {n}"
    out = []
    for d in ("/dev/serial/by-id", "/dev/serial/by-path"):
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            path = os.path.join(d, f)
            real = os.path.realpath(path)
            out.append({"path": path, "dev": real, "kind": d.rsplit("-", 1)[-1],
                        "name": f.replace("-if00-port0", "").replace("usb-", ""),
                        "used_by": used.get(real, "")})
    return out


def serial_save(body):
    """Add or change a serial instrument; applies at once (the port reopens)."""
    name = str(body.get("name", "")).strip().lower()
    cfg = {k: body[k] for k in GW.SERIAL_KEYS if k in body}
    si = GW.SERIALS.get(name)
    if si is None:
        new = {"name": name, **cfg}
        if name in STATE.data["aliases"]:
            raise ValueError(f"{name!r} is already an alias")
        si = GW.add_serial(new)               # validates
        GW.RESERVED_PORTS.add(os.path.realpath(si.port))
        with STATE.lock:
            STATE.data["serial"][name] = {k: v for k, v in new.items() if k != "name"}
            STATE.save()
        si.start_listener()
        log.info("RS-232 instrument %s added: %s %s", name, si.port, si.settings_text)
        return f"{name} added"
    merged = {"name": name, **si.config(), **cfg}
    errs = GW.serial_config_errors(merged)
    if errs:
        raise ValueError("; ".join(errs))
    with si.lock:
        si.close()
        si.configure(**cfg)
    GW.RESERVED_PORTS.add(os.path.realpath(si.port))
    with STATE.lock:
        if name in STATE.data["serial"]:
            STATE.data["serial"][name].update(cfg)
        else:
            STATE.data["overrides"].setdefault("serial", {}).setdefault(name, {}).update(cfg)
        STATE.save()
    si.start_listener()
    log.info("RS-232 instrument %s changed: %s %s", name, si.port, si.settings_text)
    return f"{name} saved; the port reopens on the next access"


def serial_delete(name):
    si = GW.SERIALS.get(name)
    if si is None:
        raise ValueError(f"no serial instrument {name}")
    if name not in STATE.data["serial"]:
        raise ValueError(f"{name} is defined in the config file; remove it there")
    with si.lock:
        si.retired = True
        si.close()
    del GW.SERIALS[name]
    with STATE.lock:
        del STATE.data["serial"][name]
        for k in [k for k, v in STATE.data["aliases"].items() if v == name]:
            del STATE.data["aliases"][k]
            GW.ALIASES.pop(k, None)
        STATE.save()
    log.info("RS-232 instrument %s deleted", name)


PROBE_BAUDS = (9600, 19200, 38400, 57600, 115200, 4800, 2400, 1200, 300)


def serial_probe(port, query="*IDN?"):
    """Find speed and terminator by sending a query at common settings (8N1).
    Sends data at wrong speeds too, so the instrument may log framing errors."""
    import serial as pyserial
    port = str(port)
    real = os.path.realpath(port)
    owner = next((si for si in GW.SERIALS.values() if os.path.realpath(si.port) == real), None)
    with GW.PORT_LOCK:
        busy = real in GW.PORTS_IN_USE
    if busy and owner is None:
        raise ValueError(f"{port} is used by an AR488 adapter")
    lock = owner.lock if owner else threading.Lock()
    with lock:
        if owner:
            owner.close()
        with GW.PORT_LOCK:
            GW.PORTS_IN_USE.add(real)
        try:
            with pyserial.Serial(port, PROBE_BAUDS[0], timeout=0.05) as s:
                time.sleep(0.2)
                for baud in PROBE_BAUDS:
                    s.baudrate = baud
                    for term in ("lf", "cr", "crlf"):
                        t = GW.TERMS[term]
                        s.write(t)
                        time.sleep(0.1)
                        s.reset_input_buffer()
                        s.write(query.encode("latin-1") + t)
                        s.flush()
                        t0, buf = time.time(), b""
                        while time.time() - t0 < 0.6 + 2000 / baud:
                            buf += s.read(256)
                            if len(buf) > 2 and buf.endswith((b"\r", b"\n")):
                                break
                        txt = buf.strip(b"\r\n")
                        if len(txt) >= 3 and all(32 <= c < 127 for c in txt):
                            ends = "crlf" if buf.endswith(b"\r\n") else "lfcr" if buf.endswith(b"\n\r") \
                                else "cr" if buf.endswith(b"\r") else "lf"
                            return {"baud": baud, "write_termination": term,
                                    "reply_termination": ends, "reply": txt.decode("latin-1")}
            return None
        finally:
            with GW.PORT_LOCK:
                GW.PORTS_IN_USE.discard(real)


def adapter_action(bus, action):
    if bus in GW.SERIALS and action == "reopen":
        si = GW.SERIALS[bus]
        with si.lock:
            si.close()
            si.open()
        return f"{bus} reopened: {si.port}, {si.settings_text}"
    a = GW.ADAPTERS.get(bus)
    if not a:
        raise ValueError(f"no bus {bus}")
    if action == "reopen":
        with a.lock:
            a.close()
            a._ensure_open()
        return f"{bus} reopened: {a.version}, {a.ser.baudrate} baud"
    if action == "ifc":
        a._run(lambda: (a._cmd("++ifc"), a._sync()))
        return f"IFC pulsed on {bus}"
    if action == "store_name":
        def f():
            a._cmd(f"++id name {bus}")
            a._cmd("++savecfg")
            time.sleep(0.3)
            a.ser.reset_input_buffer()
            return a._query("++id name")
        got = a._run(f)
        if got.lower() != bus:
            raise ValueError(f"adapter reports name {got!r} after saving")
        return f"name {bus!r} stored in the adapter"
    raise ValueError(f"unknown action {action}")


def scan_buses():
    def one(item):
        name, a = item
        try:
            SCAN[name] = {"addrs": [int(x) for x in a.find_listeners()], "t": time.time(), "error": ""}
        except Exception as e:
            SCAN[name] = {"addrs": SCAN.get(name, {}).get("addrs", []), "t": time.time(), "error": str(e)}
    with ThreadPoolExecutor(max(1, len(GW.ADAPTERS))) as pool:
        list(pool.map(one, sorted(GW.ADAPTERS.items())))
    return {n: SCAN[n] for n in sorted(SCAN)}


def set_alias(key, alias, note):
    key = registry().resolve(key)
    if key == "inst0":
        raise ValueError("the gateway itself can't get an alias")
    with STATE.lock:
        al = STATE.data["aliases"]
        for k in [k for k, v in al.items() if v == key]:
            del al[k]
            GW.ALIASES.pop(k, None)
        for a in [x.strip().lower() for x in (alias or "").split(",") if x.strip()]:
            if not ALIAS_RE.match(a) or GW.NAME_RE.match(a) or a == "inst0" or a.startswith("gpib"):
                raise ValueError(f"alias {a!r}: use letters, digits, - and _ (not gpib..., inst0)")
            if a in al and al[a] != key:
                raise ValueError(f"alias {a!r} is already used for {al[a]}")
            if a in GW.SERIALS:
                raise ValueError(f"alias {a!r} is the name of a serial instrument")
            al[a] = key
            GW.ALIASES[a] = key
        if note is not None:
            STATE.data["instruments"].setdefault(key, {})["note"] = note.strip()[:200]
        STATE.save()


def export_state():
    d = json.loads(json.dumps(STATE.data))
    d.get("web", {}).pop("pw", None)
    d["exported"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return d


def import_state(d):
    if not isinstance(d, dict):
        raise ValueError("not a gateway settings file")
    with STATE.lock:
        for k in ("aliases", "instruments", "overrides"):
            if k in d:
                if not isinstance(d[k], dict):
                    raise ValueError(f"{k} must be an object")
                STATE.data[k] = d[k]
        if "logger" in d and isinstance(d["logger"], list):
            STATE.data["logger"] = d["logger"]      # an old backup: becomes jobs at the next start
        if "jobs" in d:
            if not isinstance(d["jobs"], list):
                raise ValueError("jobs must be a list")
            STATE.data["jobs"] = [{**j, "active": False, "run": None, "next_start": None}
                                  for j in d["jobs"] if isinstance(j, dict) and "id" in j]
        STATE.save()
    GW.ALIASES.clear()
    GW.ALIASES.update(STATE.aliases())
    return ["Imported. Restart the gateway to apply bus settings and jobs; imported jobs are stopped"]


# ---- HTTP ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ar488-vxi11-web"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    # helpers
    def _send(self, code, body, ctype="application/json", headers=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _logged_in(self):
        return session_ok(self._cookie("gw_session") or "")

    def _gate(self):
        """Address allowlist, Host and (for POST) Origin. False: already answered."""
        ip = self.client_address[0]
        allowed = getattr(GW, "client_allowed", None)   # absent in the jobs self-test
        if allowed and not allowed(ip, "web"):
            self._send(403, {"error": "this address may not use the gateway"})
            return False
        host = self.headers.get("Host")
        if not host_ok(host):
            log.warning("web: refused Host %r from %s (add it to [web] allowed_hosts)", host, ip)
            self._send(403, {"error": "unknown host name; add it to [web] allowed_hosts"})
            return False
        origin = self.headers.get("Origin")
        if self.command == "POST" and origin is not None and \
                (origin == "null" or urlparse(origin).netloc.lower() != (host or "").strip().lower()):
            log.warning("web: refused POST %s from %s with Origin %r", self.path, ip, origin)
            self._send(403, {"error": "request from another site"})
            return False
        return True

    def _need_login(self):
        return self._send(401, {"error": "Log in to see this", "login": True})

    def _body(self, raw=False):
        n = int(self.headers.get("Content-Length") or 0)
        if n > (datasets.MAX_BYTES if raw else MAX_BODY):
            raise ValueError("request too large")
        if raw:                                     # a file upload: the bytes as they are
            return {"_raw": self.rfile.read(n) if n else b""}
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    # GET
    def do_GET(self):
        if not self._gate():
            return
        u = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            logged_in = self._logged_in()
            auth = {"has_password": has_password(), "logged_in": logged_in}
            if u.path == "/api/status":
                if LOGIN_TO_VIEW and not logged_in:
                    return self._send(200, {"host": os.uname().nodename, "version": GW.VERSION,
                                            "login_required": True, "auth": auth})
                return self._send(200, {**status(), "auth": auth})
            if not logged_in and (LOGIN_TO_VIEW or u.path in ("/api/trace", "/api/export")
                                  or re.fullmatch(r"/api/scripts/user/[^/]+", u.path)):
                return self._need_login()
            if u.path == "/api/trace":
                since = int(q.get("since", 0))
                with GW.TRACE_LOCK:
                    rows = [r for r in GW.TRACE if r["seq"] > since]
                return self._send(200, {"rows": rows[-500:]})
            if u.path == "/api/readme":
                try:
                    with open(os.path.join(os.path.dirname(WEB_DIR), "README.md"), encoding="utf-8") as f:
                        return self._send(200, {"text": f.read()})
                except OSError:
                    return self._send(404, {"error": "README.md isn't installed next to the gateway (run install.sh)"})
            if u.path == "/api/events":
                return self._send(200, {"events": list(GW.EVENTS)})
            if u.path == "/api/config":
                return self._send(200, effective_config())
            if u.path == "/api/ports":
                return self._send(200, {"ports": list_ports()})
            if u.path.startswith("/api/datasets"):
                try:
                    return self._datasets_get(u.path, q)
                except (KeyError, FileNotFoundError):
                    return self._send(404, {"error": "not found"})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if u.path.startswith(("/api/jobs", "/api/scripts")):
                try:
                    return self._jobs_get(u.path, q)
                except (KeyError, FileNotFoundError):
                    return self._send(404, {"error": "not found"})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if u.path == "/api/export":
                return self._send(200, json.dumps(export_state(), indent=1).encode(), "application/json",
                                  {"Content-Disposition": 'attachment; filename="ar488-vxi11-settings.json"'})
            return self._send(404, {"error": "not found"})
        except BrokenPipeError:
            pass
        except Exception as e:
            log.exception("GET %s", u.path)
            self._send(500, {"error": str(e)})

    # POST
    def do_POST(self):
        if not self._gate():
            return
        u = urlparse(self.path)
        try:
            body = self._body(raw=u.path == "/api/datasets/upload")
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad request: {e}"})
        p = u.path
        try:
            if p == "/api/login":
                ip = self.client_address[0]
                wait = login_wait(ip)
                if wait:
                    return self._send(429, {"error": f"Too many wrong passwords; try again in {int(wait // 60) + 1} min"},
                                      headers={"Retry-After": str(int(wait) + 1)})
                if check_password(str(body.get("password", ""))):
                    login_ok(ip)
                    tok = new_session()
                    return self._send(200, {"ok": True}, headers={
                        "Set-Cookie": f"gw_session={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_S}"})
                login_failed(ip)
                time.sleep(1)
                return self._send(403, {"error": "Wrong password"})
            if p == "/api/logout":
                with SESSIONS_LOCK:
                    SESSIONS.pop(self._cookie("gw_session") or "", None)
                return self._send(200, {"ok": True}, headers={"Set-Cookie": "gw_session=; Path=/; Max-Age=0"})
            if p == "/api/password":
                new = str(body.get("new", ""))
                if has_password() and not self._logged_in():
                    return self._send(403, {"error": "Log in first", "login": True})
                if len(new) < MIN_PW:
                    return self._send(400, {"error": f"Use at least {MIN_PW} characters"})
                set_password(new)
                tok = new_session()
                log.info("web password %s from %s", "changed" if body.get("change") else "set",
                         self.client_address[0])
                return self._send(200, {"ok": True}, headers={
                    "Set-Cookie": f"gw_session={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_S}"})
            # everything else changes something: password required
            if not has_password():
                return self._send(403, {"error": "Set a password on the Settings page first"})
            if not self._logged_in():
                return self._send(403, {"error": "Log in to make changes", "login": True})
            return self._send(200, self._post(p, body))
        except (ValueError, KeyError, IOError_) as e:
            msg = f"unknown instrument {e}" if isinstance(e, KeyError) else str(e)
            return self._send(400, {"error": msg})
        except GW.AdapterError as e:
            return self._send(502, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception as e:
            log.exception("POST %s", p)
            return self._send(500, {"error": str(e)})

    def _post(self, p, body):
        who = self.client_address[0]
        if p == "/api/io":
            op = body.get("op", "query")
            dev = console_device(str(body.get("resource", "")))
            data = unescape(str(body.get("data", "")))
            if body.get("newline", True) and op in ("write", "query") and not data.endswith(b"\n"):
                data += b"\n"
            tmo = int(body.get("timeout_ms", 3000))
            t0 = time.monotonic()
            reply, stb = dev_io(dev, op, data, max(100, min(tmo, 120000)))
            return {"reply": None if reply is None else reply.decode("latin-1"),
                    "reply_hex": None if reply is None else reply.hex(" "),
                    "stb": stb, "ms": round((time.monotonic() - t0) * 1000, 1)}
        if p == "/api/scan":
            return {"scan": scan_buses()}
        if p == "/api/serial/save":
            return {"ok": True, "message": serial_save(body)}
        if p == "/api/serial/delete":
            serial_delete(str(body["name"]))
            return {"ok": True}
        if p == "/api/serial/probe":
            log.info("searching serial settings on %s (from %s)", body.get("port"), who)
            return {"found": serial_probe(body["port"], str(body.get("query") or "*IDN?"))}
        if p == "/api/identify":
            key = registry().resolve(str(body["resource"]))
            cmd = str(body.get("cmd") or "*IDN?")
            reply, _ = dev_io(console_device(key), "query", unescape(cmd) + b"\n",
                              int(body.get("timeout_ms", 2000)))
            idn = (reply or b"").decode("latin-1").strip()
            with STATE.lock:
                STATE.data["instruments"].setdefault(key, {}).update({"idn": idn, "id_cmd": cmd})
                STATE.save()
            return {"idn": idn}
        if p == "/api/instrument":
            set_alias(str(body["resource"]), body.get("aliases", ""), body.get("note"))
            if body.get("forget"):
                key = registry().resolve(str(body["resource"]))
                with STATE.lock:
                    STATE.data["instruments"].pop(key, None)
                    STATE.save()
            return {"ok": True}
        if p == "/api/settings":
            notes = apply_settings(body)
            log.info("settings changed from %s: %s", who, json.dumps(body))
            return {"ok": True, "notes": notes, "config": effective_config()}
        if p == "/api/settings/reset":
            return {"ok": True, "notes": reset_overrides(str(body["section"]))}
        if p == "/api/adapter":
            msg = adapter_action(str(body["bus"]), str(body["action"]))
            log.info("%s (from %s)", msg, who)
            return {"ok": True, "message": msg}
        if p == "/api/client/disconnect":
            IS = GW.IS
            with IS.CONNECTIONS_LOCK:
                c = IS.CONNECTIONS.get(int(body["id"]))
            if not c:
                raise ValueError("client already gone")
            log.info("disconnecting client %s (from web, %s)", c.client_address[0], who)
            c.disconnect()
            return {"ok": True}
        if p == "/api/restart":
            log.info("restart requested from %s", who)
            threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            return {"ok": True}
        if p == "/api/import":
            return {"ok": True, "notes": import_state(body)}
        if p.startswith(("/api/jobs", "/api/scripts")):
            return self._jobs_post(p, body, who)
        if p == "/api/datasets/upload":
            m = datasets.import_csv(parse_qs(urlparse(self.path).query).get("name", ["data"])[-1], body["_raw"])
            log.info("data file %s imported by %s (%d rows)", m["name"], who, m["rows"])
            return {"ok": True, "dataset": m}
        m = re.fullmatch(r"/api/datasets/([0-9a-f]{8})/delete", p)
        if m:
            datasets.delete(m.group(1))
            return {"ok": True}
        raise ValueError(f"unknown request {p}")

    # imported data files
    def _datasets_get(self, path, q):
        if path == "/api/datasets":
            return self._send(200, {"datasets": datasets.list_all()})
        m = re.fullmatch(r"/api/datasets/([0-9a-f]{8})(?:/(series|data\.csv))?", path)
        if not m:
            return self._send(404, {"error": "not found"})
        did, what = m.groups()
        if what is None:
            return self._send(200, datasets.meta(did))
        p = os.path.join(datasets.path(did), "data.csv")
        if what == "data.csv":
            with open(p, "rb") as f:
                return self._send(200, f.read(), "text/csv", {"Content-Disposition": f'attachment; filename="{did}.csv"'})
        num = lambda k: float(q[k]) if q.get(k) not in (None, "") else None
        cols = [c for c in q.get("cols", "").split(",") if c]
        return self._send(200, series.series(p, cols, num("from"), num("to"), int(q.get("max") or 0)),
                          "application/octet-stream")

    # jobs, runs and scripts
    RUN_RE = re.compile(r"/api/jobs/([0-9a-f]{8})/runs/([\w.-]+?)(?:/(data\.csv|data|series|log|files|file|notes)(?:/(.+))?)?")

    def _jobs_get(self, path, q):
        if path == "/api/jobs":
            return self._send(200, jobs.status())
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})/latest", path)
        if m:
            return self._send(200, jobs.latest(m.group(1)))
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})/runs", path)
        if m:
            jobs.cfg_of(m.group(1))
            return self._send(200, {"runs": jobs.list_runs(m.group(1))})
        m = self.RUN_RE.fullmatch(path)
        if m:
            jid, rid, what, name = m.groups()
            jobs.cfg_of(jid)
            if not os.path.isdir(jobs.run_dir(jid, rid)):
                return self._send(404, {"error": "no such run"})
            if what == "data":
                return self._send(200, {**jobs.read_data(jid, rid, int(q.get("offset", 0)),
                                                         max(1, min(200000, int(q.get("tail", 20000))))),
                                        "notes": jobs.notes(jid, rid)})
            if what == "series":
                num = lambda k: float(q[k]) if q.get(k) not in (None, "") else None
                cols = [c for c in q.get("cols", "").split(",") if c]
                body = series.series(os.path.join(jobs.run_dir(jid, rid), "data.csv"), cols,
                                     num("from"), num("to"), int(q.get("max") or 0))
                return self._send(200, body, "application/octet-stream")
            if what == "data.csv":
                since = float(q["since"]) if q.get("since") not in (None, "") else None
                return self._send(200, jobs.data_csv(jid, rid, since), "text/csv; charset=utf-8")
            if what == "notes":
                return self._send(200, {"notes": jobs.notes(jid, rid)})
            if what == "log":
                return self._send(200, {"log": jobs.log_tail(jid, rid)})
            if what == "files":
                return self._send(200, {"files": jobs.run_files(jid, rid)})
            if what == "file" and name:
                fp = jobs.file_path(jid, rid, name)
                with open(fp, "rb") as f:
                    data = f.read()
                job = re.sub(r"[^\w-]+", "_", jobs.cfg_of(jid)["name"])
                fname = f"{job}_{rid}_{os.path.basename(fp)}"
                ctype = "text/csv" if fp.endswith(".csv") else "text/plain; charset=utf-8" \
                    if fp.endswith((".log", ".txt", ".json")) else "application/octet-stream"
                return self._send(200, data, ctype, {"Content-Disposition": f'attachment; filename="{fname}"'})
            return self._send(200, {**jobs.run_info(jid, rid), "files": jobs.run_files(jid, rid),
                                    "notes": jobs.notes(jid, rid)})
        if path == "/api/scripts":
            return self._send(200, {"scripts": jobs.list_scripts(), "python": jobs.PYTHON})
        m = re.fullmatch(r"/api/scripts/(builtin|user)/([\w.-]+\.py)(/describe)?", path)
        if m:
            ref = f"{m.group(1)}/{m.group(2)}"
            if m.group(3):
                return self._send(200, jobs.describe(ref))
            return self._send(200, {"ref": ref, "source": jobs.read_script(ref)})
        return self._send(404, {"error": "not found"})

    def _jobs_post(self, p, body, who):
        if p == "/api/jobs/save":
            jid = jobs.save_job(body)
            if body.get("start"):
                jobs.activate(jid)
            log.info("job %s saved by %s", body.get("name"), who)
            return {"ok": True, "id": jid}
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})/(start|stop|pause|resume|delete)", p)
        if m:
            jid, act = m.groups()
            name = jobs.cfg_of(jid)["name"]
            if act == "start":
                jobs.activate(jid)
            elif act == "stop":
                jobs.deactivate(jid, f"stopped from the web ({who})")
            elif act == "pause":
                jobs.pause(jid, who)
            elif act == "resume":
                jobs.resume(jid, who)
            else:
                jobs.delete_job(jid)
            log.info("job %s: %s from %s", name, act, who)
            return {"ok": True}
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})/runs/([\w.-]+)/delete", p)
        if m:
            jobs.delete_run(*m.groups())
            return {"ok": True}
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})/runs/([\w.-]+)/note", p)
        if m:
            jid, rid = m.groups()
            jobs.cfg_of(jid)
            if not os.path.isdir(jobs.run_dir(jid, rid)):
                raise ValueError(f"no such run {rid}")
            return {"ok": True, "notes": jobs.add_note(jid, rid, body.get("text", ""), body.get("t"), who)}
        if p == "/api/scripts/save":
            ref = jobs.save_script(str(body.get("name", "")).strip(), str(body.get("source", "")))
            log.info("script %s saved by %s", ref, who)
            return {"ok": True, "ref": ref}
        if p == "/api/scripts/delete":
            jobs.delete_script(str(body.get("ref", "")))
            return {"ok": True}
        raise ValueError(f"unknown request {p}")

class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def bind_gateway(gw, state, config_path):
    """Hook up the gateway module and state (also used by jobs without the web page)."""
    global GW, STATE, CONFIG_PATH
    GW, STATE, CONFIG_PATH = gw, state, config_path
    datasets.init(state.dir)


def start(gw, state, config_path, server_cfg, bind="0.0.0.0", port=8080):
    bind_gateway(gw, state, config_path)
    HEALTH.start()
    srv = Server((bind, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    log.info("web interface on http://%s:%d/ (settings in %s)", os.uname().nodename, port, state.dir)
    return srv
