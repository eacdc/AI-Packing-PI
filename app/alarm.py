"""Buzzer / tower light output on a GPIO pin.

It beeps for as long as an alert is open on the screen and stops when the operator taps
OK, checked (or the lot ends). The station keeps checking books while it beeps.

A Pi pin gives only 3.3 V and a few mA: the buzzer itself goes through a relay or transistor
module, never straight on the pin.
"""
from __future__ import annotations

import logging
import threading

log = logging.getLogger("alarm")


class Alarm:
    def __init__(self, cfg: dict, mock: bool):
        self.pin = cfg.get("buzzer_pin")
        self.on_s = max(0.05, float(cfg.get("beep_on_ms", 500)) / 1000)
        self.off_s = max(0.0, float(cfg.get("beep_off_ms", 500)) / 1000)   # 0 = steady (tower light)
        self.mock = mock
        self.active = False
        self.lock = threading.Lock()
        self._test_timer: threading.Timer | None = None
        self.dev = None
        if self.pin is not None and not mock:
            from gpiozero import DigitalOutputDevice

            self.dev = DigitalOutputDevice(int(self.pin), active_high=bool(cfg.get("active_high", True)),
                                           initial_value=False)

    def set(self, active: bool) -> None:
        """On while an alert is open. Called after every change on the screen; repeats are ignored."""
        with self.lock:
            if active == self.active:
                return
            self.active = active
            self._cancel_test()
            self._output(active)

    def trigger(self) -> None:
        self.set(True)

    def test(self, seconds: float = 5.0) -> None:
        """Settings > Test buzzer: steady on for a few seconds (easy to read on a multimeter)."""
        with self.lock:
            if self.active:
                return   # an alert is beeping already
            self._cancel_test()
            self._write(True, steady=True)
            self._test_timer = threading.Timer(seconds, self._end_test)
            self._test_timer.daemon = True
            self._test_timer.start()

    def _end_test(self) -> None:
        with self.lock:
            self._test_timer = None
            if not self.active:
                self._write(False)

    def _cancel_test(self) -> None:
        if self._test_timer is not None:
            self._test_timer.cancel()
            self._test_timer = None

    def _output(self, on: bool) -> None:
        self._write(on, steady=self.off_s == 0)

    def _write(self, on: bool, steady: bool = False) -> None:
        if self.pin is None:
            return
        if self.dev is None:
            log.info("mock buzzer (GPIO%s): %s", self.pin, ("ON" if steady else "BEEPING") if on else "OFF")
            return
        if not on:
            self.dev.off()      # also stops a running blink
        elif steady:
            self.dev.on()
        else:
            self.dev.blink(on_time=self.on_s, off_time=self.off_s, n=None, background=True)

    def close(self) -> None:
        with self.lock:
            self._cancel_test()
            if self.dev is not None:
                self.dev.off()
                self.dev.close()
