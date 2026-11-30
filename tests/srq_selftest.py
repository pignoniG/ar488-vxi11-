"""Self-test of SRQ (service request) support, without hardware or a running gateway.

Runs the gateway's VXI-11 server in this process on private ports (not registered
with rpcbind, so the real gateway isn't disturbed) with a simulated AR488 bus
"gpib9", and drives it with the bundled VXI-11 client and its interrupt server:

- create_intr_chan + device_enable_srq; an instrument raising SRQ reaches the
  client as device_intr_srq with the client's handle
- the status byte taken by the gateway's poll is handed to the next serial poll
- two links on one connection share its interrupt channel; destroying one link
  keeps it for the other
- an SRQ from an instrument nobody waits for is kept, not signalled
- disabling SRQ stops the bus watch; RS-232-less inst0 refuses SRQ

    python3 tests/srq_selftest.py
"""
import logging
import os
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


class FakeBus:
    """Stands in for AR488Adapter: SRQ line and serial poll only."""
    name = "gpib9"

    def __init__(self):
        self.stb = {}               # addr -> status byte; bit 6 (RQS) = requesting
        self.polls = {}             # addr -> serial polls
        self.line_checks = 0
        self.lock = threading.Lock()

    def raise_srq(self, addr, stb):
        with self.lock:
            self.stb[addr] = stb | 0x40

    def srq_line(self):
        with self.lock:
            self.line_checks += 1
            return any(v & 0x40 for v in self.stb.values())

    def spoll(self, addr):
        with self.lock:
            self.polls[addr] = self.polls.get(addr, 0) + 1
            v = self.stb.get(addr, 0)
            self.stb[addr] = v & ~0x40          # a serial poll clears RQS
            return v


class Waiter:
    def __init__(self):
        self.ev = threading.Event()
        self.n = 0

    def srq_callback(self):
        self.n += 1
        self.ev.set()


def main():
    logging.basicConfig(level=logging.DEBUG if os.environ.get("SRQ_DEBUG") else logging.WARNING, format="    server: %(name)s: %(message)s")
    import ar488_vxi11 as gw
    from vxi11_server import instrument_server as IS
    from vxi11_server import vxi11 as V

    gw.SRQ_POLL_S = 0.02
    bus = FakeBus()
    gw.ADAPTERS["gpib9"] = bus
    IS.Vxi11Server._device_registry = gw.GatewayRegistry()
    abort = IS.Vxi11AbortServer()
    core = IS.Vxi11CoreServer(abort.server_address[1])
    core.device_register("inst0", gw.GatewayInfoDevice)
    for s in (abort, core):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    port = core.server_address[1]

    intr = V.IntrServer.getServer()
    intr_port = intr.server_address[1]
    c = V.CoreClient("127.0.0.1", port)
    me = int.from_bytes(bytes([127, 0, 0, 1]), "big")

    def link(name):
        err, lid, _, _ = c.create_link(1, False, 0, name.encode())
        assert err == 0, (name, err)
        return lid

    print("interrupt channel and SRQ")
    l5 = link("gpib9,5")
    check(c.create_intr_chan(me, intr_port, V.DEVICE_INTR_PROG, V.DEVICE_INTR_VERS, V.DEVICE_TCP) == 0,
          "create_intr_chan")
    check(c.create_intr_chan(me, intr_port, V.DEVICE_INTR_PROG, V.DEVICE_INTR_VERS, V.DEVICE_TCP) == 0,
          "asking again for the same channel is fine")
    w5, h5 = Waiter(), struct.pack("!L", 5005)
    V.IntrServer.register_dev(h5, w5)
    check(c.device_enable_srq(l5, True, h5) == 0, "device_enable_srq on a GPIB instrument")
    time.sleep(0.2)
    check(bus.line_checks > 0, f"the bus watch runs ({bus.line_checks} line checks)")
    bus.raise_srq(5, 0x10)
    check(w5.ev.wait(3), "SRQ from address 5 reaches the client")
    err, stb = c.device_read_stb(l5, 0, 1000, 0)
    check(err == 0 and stb == 0x50, f"next serial poll gives the status byte from the SRQ poll ({stb:#x})")
    check(bus.polls.get(5) == 1, "... without polling the instrument again")
    err, stb = c.device_read_stb(l5, 0, 1000, 0)
    check(err == 0 and stb == 0x10 and bus.polls.get(5) == 2, f"the poll after that asks the instrument ({stb:#x})")

    print("two links on one connection")
    l7 = link("gpib9,7")
    w7, h7 = Waiter(), struct.pack("!L", 5007)
    V.IntrServer.register_dev(h7, w7)
    check(c.device_enable_srq(l7, True, h7) == 0, "SRQ enabled on a second link")
    w5.ev.clear()
    n5 = w5.n
    bus.raise_srq(7, 0x01)
    check(w7.ev.wait(3), "SRQ from address 7 reaches the second link's handle")
    time.sleep(0.2)
    check(w5.n == n5, "... and not the first link's")
    check(c.destroy_link(l5) == 0, "first link destroyed")
    w7.ev.clear()
    c.device_read_stb(l7, 0, 1000, 0)
    bus.raise_srq(7, 0x02)
    check(w7.ev.wait(3), "the second link still gets SRQs (channel belongs to the connection)")
    c.device_read_stb(l7, 0, 1000, 0)

    print("nobody waiting")
    gw.note("gpib9,9", "test", "write")          # a known instrument on the bus
    bus.raise_srq(9, 0x20)
    deadline = time.time() + 3
    while time.time() < deadline and "gpib9,9" not in gw.PENDING_STB:
        time.sleep(0.05)
    check(gw.PENDING_STB.get("gpib9,9", (0,))[0] == 0x60, "SRQ from address 9 polled and kept")
    check(not bus.srq_line(), "the SRQ line is released")
    l9 = link("gpib9,9")
    err, stb = c.device_read_stb(l9, 0, 1000, 0)
    check(stb == 0x60, f"a later serial poll of 9 still sees RQS ({stb:#x})")

    print("disable and refusals")
    check(c.device_enable_srq(l7, False, h7) == 0, "SRQ disabled")
    time.sleep(0.2)
    n = bus.line_checks
    time.sleep(0.3)
    check(bus.line_checks == n, "the bus watch stops when nobody waits for SRQ")
    l0 = link("inst0")
    check(c.device_enable_srq(l0, True, h7) == V.ERR_OPERATION_NOT_SUPPORTED, "inst0 refuses SRQ")
    check(c.destroy_intr_chan() == 0, "destroy_intr_chan")
    check(c.destroy_intr_chan() == V.ERR_CHANNEL_NOT_ESTABLISHED, "... twice: not established")

    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    rc = main()
    sys.stdout.flush()
    os._exit(rc)        # server handler threads would keep the process alive
