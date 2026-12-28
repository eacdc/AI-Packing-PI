"""Divert signal: tells the line's own controller (PLC) which books must take the other conveyor.

One short pulse for every book that is not certainly good, always the same time after that book
reached the sensor. How long a check takes changes from book to book; the pulse does not, so the
controller can count its own fixed time from it and also take the books before and after.

A Pi pin gives only 3.3 V and a few mA: the controller is connected through a relay or
optocoupler module, never straight to the pin.
"""
from __future__ import annotations

import heapq
import logging
import threading
import time

log = logging.getLogger("divert")


class DivertSignal:
    def __init__(self, cfg: dict, mock: bool):
        self.cfg = cfg            # read again for every pulse, so a change in Settings works at once
        self.pin = cfg.get("pin")
        self.dev = None
        self._due: list[float] = []
        self._wake = threading.Condition()
        self._test_until = 0.0
        self._closed = False
        if self.pin is None:
            return
        if not mock:
            from gpiozero import DigitalOutputDevice

            self.dev = DigitalOutputDevice(int(self.pin), active_high=bool(cfg.get("active_high", True)),
                                           initial_value=False)
        threading.Thread(target=self._run, daemon=True, name="divert").start()

    def schedule(self, sensor_t: float) -> int:
        """Ask for a pulse delay_ms after sensor_t (time.monotonic() when the book reached the sensor).

        Returns how many ms too late it already is (0 = in time). A late pulse is still sent."""
        if self.pin is None:
            return 0
        due = sensor_t + self.cfg["delay_ms"] / 1000
        late = max(0, round((time.monotonic() - due) * 1000))
        with self._wake:
            heapq.heappush(self._due, due)
            self._wake.notify()
        return late

    def test(self, seconds: float = 5.0) -> None:
        """Settings > Test divert: steady on for a few seconds (easy to read on a multimeter)."""
        with self._wake:
            self._test_until = time.monotonic() + seconds
            self._wake.notify()

    def _run(self) -> None:
        while True:
            with self._wake:
                while True:
                    if self._closed:
                        return
                    now = time.monotonic()
                    if self._test_until > now:
                        seconds = self._test_until - now
                        self._test_until = 0.0
                        break
                    if self._due and self._due[0] <= now:
                        heapq.heappop(self._due)
                        seconds = self.cfg["pulse_ms"] / 1000
                        break
                    self._wake.wait(self._due[0] - now if self._due else None)
            self._write(True)
            time.sleep(seconds)
            self._write(False)
            time.sleep(0.02)      # two books close together stay two pulses

    def _write(self, on: bool) -> None:
        if self.dev is None:
            log.info("mock divert signal (GPIO%s): %s", self.pin, "ON" if on else "OFF")
        elif on:
            self.dev.on()
        else:
            self.dev.off()

    def close(self) -> None:
        with self._wake:
            self._closed = True
            self._wake.notify()
        if self.dev is not None:
            self.dev.off()
            self.dev.close()
