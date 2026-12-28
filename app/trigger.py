"""Autonics photo sensor -> PC817 optocoupler -> Pi GPIO.

The sensor's 24 V output never touches the Pi: the optocoupler output pulls the
GPIO low (active_low) while a book is in front of the sensor.
"""
from __future__ import annotations

import time
from typing import Callable


class SensorTrigger:
    def __init__(self, cfg: dict):
        from gpiozero import DigitalInputDevice

        # pull_up=True makes the input active when low; pull_up=False active when high.
        self.dev = DigitalInputDevice(cfg["pin"], pull_up=bool(cfg["active_low"]))

    def start(self, on_book_start: Callable[[float], None], on_book_end: Callable[[float], None]) -> None:
        self.dev.when_activated = lambda: on_book_start(self._edge_time(self.dev.active_time))
        self.dev.when_deactivated = lambda: on_book_end(self._edge_time(self.dev.inactive_time))

    @staticmethod
    def _edge_time(age: float | None) -> float:
        """When the signal really changed. On a busy Pi this code can run a good while later, and
        counting the photo delay from then would take the photo too late."""
        return time.monotonic() - (age if age is not None and 0 <= age < 2 else 0.0)

    def close(self) -> None:
        self.dev.close()
