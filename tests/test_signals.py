"""One book, one count: a second sensor signal for the same book, a line that speeds up, noise,
and the time a photo is taken. Run: python tests/test_signals.py"""
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.alarm import Alarm  # noqa: E402
from app.config import Config  # noqa: E402
from app.inspector import Inspector  # noqa: E402
from app.matcher import ignore_boxes  # noqa: E402
from app.store import Store  # noqa: E402
from app.trigger import SensorTrigger  # noqa: E402
from test_book_area import CFG, OTHER, TITLE, page, shot  # noqa: E402

GOOD, WRONG = page(TITLE), page(OTHER, 5)


def station() -> Inspector:
    cfg = Config(Path(__file__).resolve().parent.parent / "config.yaml")
    assert cfg["sensor"]["second_signal"] > 0
    cfg.values["matching"] = dict(CFG)
    cfg.values["alarm"]["alert_seconds"] = 0
    cfg.values["trial"]["record"] = False
    cfg.data_dir = Path(tempfile.mkdtemp())
    return Inspector(cfg, None, Store(cfg.data_dir), Alarm({}, True))


class Line:
    """Sends signals with made-up times and hands over the photo each would have given."""

    def __init__(self):
        self.st, self.t, self.n = station(), 1000.0, 0
        self.st.start_lot("J1", "Atlas", "", "page")

    def signal(self, t: float, p: np.ndarray, dx: int = 0, on: float = 0.1) -> None:
        note = self.st.on_signal(t)
        if note is None:
            self.st._current = None
            return
        self.n += 1
        trig = self.st._current = {"seq": self.n, "t": t, "end": t + on, **note}
        if on * 1000 >= self.st.cfg["sensor"]["min_pulse_ms"]:
            self.st.handle_photo(shot(p, dx, 3000 + self.n), trig)

    def books(self, count: int, period: float = 1.0, p: np.ndarray = GOOD) -> None:
        for _ in range(count):
            self.t += period
            self.signal(self.t, p)

    @property
    def counts(self) -> tuple:
        lot = self.st.lot
        return lot["ok"], lot["alerts"], lot["partial"], lot["repeats"]


def test_second_signal_of_a_book_is_not_counted():
    line = Line()
    line.books(12)
    assert line.counts == (12, 0, 0, 0)
    line.signal(line.t + 0.35, GOOD, dx=-640)      # half a book further on: the photo shows that
    line.signal(line.t + 0.15, GOOD, dx=-250)      # impossibly soon: no photo needed
    assert line.counts == (12, 0, 0, 2) and line.st.alert is None
    line.books(3)
    assert line.counts == (15, 0, 0, 2)


def test_early_whole_books_are_still_checked():
    """A wrong book that comes early must alert, and a faster line must not lose books."""
    line = Line()
    line.books(12)
    line.signal(line.t + 0.5, WRONG)
    assert line.counts == (12, 1, 0, 0) and line.st.alert["kind"] == "different"
    line.t += 0.5
    line.books(20, period=0.5)
    assert line.counts == (32, 1, 0, 0)


def test_noise_and_stops_do_not_hide_the_next_book():
    line = Line()
    line.books(12)
    line.signal(line.t + 0.95, GOOD, on=0.004)     # a noise blip just before the book
    line.books(1)
    assert line.counts == (13, 0, 0, 0)
    line.t += 60                                   # the line stood still
    line.books(5)
    assert line.counts == (18, 0, 0, 0)


def test_photo_is_timed_from_the_real_signal():
    """The delay counts from the signal itself, also when the Pi notices it late."""
    assert SensorTrigger._edge_time(None) <= time.monotonic()
    assert abs(time.monotonic() - SensorTrigger._edge_time(0.12) - 0.12) < 0.02
    assert abs(time.monotonic() - SensorTrigger._edge_time(1e9)) < 0.02     # a clock that makes no sense

    taken, done = [], threading.Event()

    class Camera:
        def grab(self):
            taken.append(time.monotonic())
            return np.zeros((800, 1280), np.uint8)

    st = station()
    st.camera = Camera()
    st.cfg.values["sensor"]["capture_delay_ms"] = 200
    st.handle_photo = lambda photo, trig: (taken.append(trig["late_ms"]), done.set())
    signal = time.monotonic() - 0.12               # noticed 120 ms late
    st.on_book_start(signal)
    assert done.wait(2)
    assert 0.195 < taken[0] - signal < 0.26, taken[0] - signal
    assert 0 <= taken[1] < 60


def test_ignore_boxes_follow_the_crop():
    cam = {"width": 1280, "height": 800, "rotate": 0, "crop": [330, 84, 950, 590], "ignore": [[1130, 0, 150, 228]]}
    assert np.allclose(ignore_boxes(cam), [(800 / 950, -84 / 590, 150 / 950, 228 / 590)])
    assert ignore_boxes({**cam, "crop": None, "ignore": []}) == []


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("ok", name)
            except AssertionError as e:
                failed += 1
                print("FAILED", name, e)
    sys.exit(bool(failed))
