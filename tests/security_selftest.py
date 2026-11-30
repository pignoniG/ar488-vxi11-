"""Self-test of the access checks: login lockout, Host/Origin checks, pages that
need a login, [web] login_to_view and the [security] allow list (web and
VXI-11). No hardware, no running gateway needed: the web server runs in this
process on port 8092 (all interfaces, to test a non-loopback client).

    python3 tests/security_selftest.py
"""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
PORT = 8092
FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))     # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def req(method, path, body=None, host=None, origin=None, cookie=None, ip="127.0.0.1"):
    c = http.client.HTTPConnection(ip, PORT, timeout=10)
    h = {"Host": host or f"{ip}:{PORT}"}
    if origin:
        h["Origin"] = origin
    if cookie:
        h["Cookie"] = cookie
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    try:
        d = json.loads(raw)
    except ValueError:
        d = {}
    return r.status, d, r.getheader("Set-Cookie") or "", r.getheader("Retry-After")


def main():
    import logging
    logging.basicConfig(level=logging.WARNING, format="    server: %(name)s: %(message)s")
    import ar488_vxi11 as gw
    import webui
    from vxi11_server import instrument_server as IS

    node = os.uname().nodename
    print("host names")
    for h, want in ((f"127.0.0.1:{PORT}", True), ("192.168.1.187", True), ("[::1]:8080", True),
                    (f"{node}:8080", True), (f"{node}.local", True), (f"{node.upper()}.LOCAL.", True),
                    ("localhost:8080", True), ("evil.example", False), (f"{node}.evil.example", False),
                    ("gpib.lab.example", False), ("", True)):
        check(webui.host_ok(h) == want, f"Host {h!r} -> {want}")
    webui.configure({"allowed_hosts": ["gpib.lab.example"]})
    check(webui.host_ok("gpib.lab.example:8080"), "allowed_hosts adds a name")

    print("allow list")
    gw.set_allow([])
    check(gw.client_allowed("10.1.2.3"), "no list: everyone")
    gw.set_allow(["192.168.1.0/24", "not-a-net"])
    check(gw.client_allowed("192.168.1.50"), "in the list")
    check(not gw.client_allowed("10.1.2.3"), "outside the list")
    check(gw.client_allowed("127.0.0.1") and gw.client_allowed("::1"), "loopback always")
    check(gw.client_allowed("::ffff:192.168.1.9"), "IPv4-mapped address")
    check(not gw.client_allowed("garbage"), "bad address refused")
    gw.set_allow(["bad"])
    check(not gw.client_allowed("192.168.1.50") and gw.client_allowed("127.0.0.1"),
          "only bad entries: loopback only, not everyone")
    IS.ACCESS_CHECK = gw.client_allowed
    gw.set_allow(["192.168.1.0/24"])
    check(IS.Vxi11Server.verify_request(None, None, ("192.168.1.9", 1000)), "VXI-11 accepts a listed client")
    check(not IS.Vxi11Server.verify_request(None, None, ("10.0.0.9", 1000)), "VXI-11 refuses others")
    IS.ACCESS_CHECK = None
    gw.set_allow([])

    tmp = tempfile.mkdtemp(prefix="gwsec-")
    state = webui.State(tmp)
    stub = types.SimpleNamespace(AdapterError=type("AdapterError", (Exception,), {}), VERSION="test",
                                 TRACE=[{"seq": 1, "t": 0}], TRACE_LOCK=threading.Lock(), EVENTS=[],
                                 client_allowed=gw.client_allowed)
    webui.bind_gateway(stub, state, "/dev/null")
    srv = webui.Server(("0.0.0.0", PORT), webui.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    print("password")
    st, d, _, _ = req("POST", "/api/password", {"new": "short"})
    check(st == 400 and "10" in d.get("error", ""), "fewer than 10 characters refused")
    st, d, ck, _ = req("POST", "/api/password", {"new": "selftest-pw-1"})
    check(st == 200, "password set")
    cookie = ck.split(";")[0]

    print("Host and Origin")
    st, _, _, _ = req("GET", "/", host="attacker.example")
    check(st == 403, "page with a foreign Host: 403")
    st, _, _, _ = req("GET", "/api/events", host="attacker.example")
    check(st == 403, "API with a foreign Host: 403")
    st, _, _, _ = req("POST", "/api/logout", {}, origin="http://attacker.example")
    check(st == 403, "POST from another site: 403")
    st, _, _, _ = req("POST", "/api/logout", {}, origin="null")
    check(st == 403, "POST with Origin null: 403")
    st, _, _, _ = req("POST", "/api/logout", {}, origin=f"http://127.0.0.1:{PORT}")
    check(st == 200, "POST from the page itself: 200")

    print("pages that need a login")
    for path in ("/api/trace", "/api/export", "/api/scripts/user/x.py"):
        st, d, _, _ = req("GET", path)
        check(st == 401 and d.get("login"), f"{path} without login: 401")
    st, d, _, _ = req("GET", "/api/trace", cookie=cookie)
    check(st == 200 and d.get("rows"), "/api/trace with login: 200")
    st, _, _, _ = req("GET", "/api/events")
    check(st == 200, "/api/events without login: still open")
    webui.LOGIN_TO_VIEW = True
    st, d, _, _ = req("GET", "/api/status")
    check(st == 200 and d.get("login_required") and "buses" not in d, "login_to_view: status says log in")
    st, _, _, _ = req("GET", "/api/events")
    check(st == 401, "login_to_view: /api/events 401")
    st, _, _, _ = req("GET", "/api/events", cookie=cookie)
    check(st == 200, "login_to_view: /api/events with login 200")
    webui.LOGIN_TO_VIEW = False

    print("login lockout (5 wrong passwords take ~5 s)")
    for i in range(webui.LOCK_N):
        st, _, _, _ = req("POST", "/api/login", {"password": f"wrong{i}"})
    check(st == 403, "wrong password: 403")
    st, d, _, ra = req("POST", "/api/login", {"password": "selftest-pw-1"})
    check(st == 429 and ra, f"after {webui.LOCK_N} wrong: even the right one waits (429, Retry-After {ra})")
    ip = lan_ip()
    if ip:
        st, _, _, _ = req("POST", "/api/login", {"password": "selftest-pw-1"}, ip=ip)
        check(st == 200, f"another address ({ip}) can still log in")
    with webui.FAILS_LOCK:
        webui.FAILS.clear()
        webui.FAILS_ALL.clear()
    st, _, _, _ = req("POST", "/api/login", {"password": "selftest-pw-1"})
    check(st == 200, "after the wait: login works")
    with webui.FAILS_LOCK:
        webui.FAILS_ALL.extend([time.time()] * webui.GLOBAL_N)
    st, _, _, _ = req("POST", "/api/login", {"password": "selftest-pw-1"})
    check(st == 429, f"{webui.GLOBAL_N} failures from everyone in a minute: 429")
    with webui.FAILS_LOCK:
        webui.FAILS_ALL.clear()

    print("allow list on the web page")
    if ip:
        gw.set_allow(["10.99.0.0/16"])
        st, _, _, _ = req("GET", "/api/events", ip=ip)
        check(st == 403, f"{ip} not in the list: 403")
        st, _, _, _ = req("GET", "/api/events")
        check(st == 200, "loopback still works")
        gw.set_allow([])
    else:
        print("  skip (no LAN address)")

    srv.shutdown()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
