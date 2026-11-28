"""Noisy sine wave, no instrument needed: try out jobs, schedules and the charts."""
import math
import random
import time

import gwjob
from pymeasure.experiment import FloatParameter, IntegerParameter, Procedure


class SimulatedData(Procedure):
    """Produce a noisy sine wave, one point per interval."""

    amplitude = FloatParameter("Amplitude", units="V", default=1)
    period = FloatParameter("Period", units="s", default=60, minimum=0.1)
    noise = FloatParameter("Noise", units="V", default=0.05, minimum=0)
    interval = FloatParameter("Interval", units="s", default=1, minimum=0.05)
    points = IntegerParameter("Points (0 = until stopped)", default=0, minimum=0, maximum=10**9)

    DATA_COLUMNS = ["Time", "Elapsed (s)", "Value (V)"]

    def execute(self):
        t0 = gwjob.run_started
        n = 0
        while not self.should_stop():
            t = time.time()
            v = self.amplitude * math.sin(2 * math.pi * t / self.period)
            self.emit("results", {"Time": round(t, 3), "Elapsed (s)": round(t - t0, 3),
                                  "Value (V)": v + random.gauss(0, self.noise)})
            n += 1
            if self.points:
                self.emit("progress", 100 * n / self.points)
                if n >= self.points:
                    break
            if gwjob.sleep(self.interval):
                break
