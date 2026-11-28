"""Log a multimeter's readings at a fixed interval (pymeasure procedure).

Works with the Keithley 2000 (GPIB or RS-232) and the HP 3456A. The instrument
is any name the gateway knows: an alias (k2000), gpib1,22 or asrl0.
"""
import time

import gwjob
from pymeasure.experiment import FloatParameter, ListParameter, Parameter, Procedure

FUNCTIONS = ["DC voltage", "AC voltage", "2-wire resistance", "4-wire resistance"]


class DMMLogger(Procedure):
    """Read a multimeter at a fixed interval, until stopped or for a set duration."""

    meter = ListParameter("Meter", choices=["Keithley 2000", "HP 3456A"], default="Keithley 2000")
    instrument = Parameter("Instrument", default="k2000")
    function = ListParameter("Function", choices=FUNCTIONS, default="DC voltage")
    nplc = FloatParameter("Integration time", units="PLC", default=1, minimum=0.01, maximum=100)
    interval = FloatParameter("Interval", units="s", default=1, minimum=0, maximum=86400)
    duration = FloatParameter("Duration (0 = until stopped)", units="s", default=0, minimum=0)

    DATA_COLUMNS = ["Time", "Elapsed (s)", "Reading"]

    def startup(self):
        resource = gwjob.resource(self.instrument)
        if self.meter == "Keithley 2000":
            from pymeasure.instruments.keithley import Keithley2000
            self.dmm = Keithley2000(resource, timeout=20000)
            mode, scpi = {"DC voltage": ("voltage", "VOLT"), "AC voltage": ("voltage ac", "VOLT:AC"),
                          "2-wire resistance": ("resistance", "RES"),
                          "4-wire resistance": ("resistance 4W", "FRES")}[self.function]
            self.dmm.write(":INIT:CONT OFF")        # READ? triggers each reading itself
            self.dmm.mode = mode
            self.dmm.auto_range()
            self.dmm.write(f":SENS:{scpi}:NPLC {min(max(self.nplc, 0.01), 10):g}")
            self._read = lambda: float(self.dmm.ask(":READ?").split(",")[0])
        else:
            from pymeasure.instruments.hp import HP3456A
            self.dmm = HP3456A(resource, timeout=20000)
            self.dmm.reset()
            time.sleep(1)
            self.dmm.function_ = {"DC voltage": "DCV", "AC voltage": "ACV",
                                  "2-wire resistance": "R2W",
                                  "4-wire resistance": "R4W"}[self.function]
            self.dmm.autorange()
            self.dmm.trigger_mode = "hold"
            self.dmm.nplc = min([0.01, 0.1, 1, 10, 100], key=lambda v: abs(v - self.nplc))
            self._read = lambda: self.dmm.reading

    def execute(self):
        t0 = gwjob.run_started
        nxt = time.time()
        while not self.should_stop():
            t = time.time()
            self.emit("results", {"Time": round(t, 3), "Elapsed (s)": round(t - t0, 3),
                                  "Reading": self._read()})
            if self.duration:
                self.emit("progress", min(100.0, 100 * (t - t0) / self.duration))
                if t - t0 >= self.duration:
                    break
            nxt += self.interval
            delay = nxt - time.time()
            if delay < 0:
                nxt = time.time()
            elif gwjob.sleep(delay):
                break

    def shutdown(self):
        dmm = getattr(self, "dmm", None)
        if dmm is not None:
            dmm.adapter.close()
