"""Alerts that close by themselves, touching books, a jam, the signal for the other conveyor, and an
offline start without a job number. Run: python tests/test_divert.py"""
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.alarm import Alarm  # noqa: E402
from app.config import Config  # noqa: E402
from app.divert import DivertSignal  # noqa: E402
from app.inspector import Inspector  # noqa: E402
from app.store import Store  # noqa: E402
from test_book_area import CFG, OTHER, TITLE, page, shot  # noqa: E402

GOOD, WRONG = page(TITLE), page(OTHER, 5)


class FakeDivert:
    pin, dev = 22, None

    def __init__(self):
        self.asked = []

    def schedule(self, t):
        self.asked.append(t)
        return 0


def station(**alarm) -> Inspector:
    cfg = Config(Path(__file__).resolve().parent.parent / "config.yaml")
    cfg.values["matching"] = {**CFG, "partial_alert_after": 1}
    cfg.values["alarm"].update(alarm)
    cfg.values["trial"]["record"] = False
    cfg.data_dir = Path(tempfile.mkdtemp())
    return Inspector(cfg, None, Store(cfg.data_dir), Alarm({}, True), FakeDivert())


def show(st, p, dx=0, t=0.0):
    show.n = getattr(show, "n", 0) + 1
    st.handle_photo(shot(p, dx, 5000 + show.n), {"seq": show.n, "t": t, "end": None})


def taught(**alarm) -> Inspector:
    st = station(**alarm)
    st.start_lot("J1", "Atlas", "", "page")
    for _ in range(5):
        show(st, GOOD)
    assert st.state == "running", st.message
    return st


def test_alert_closes_by_itself_and_checking_goes_on():
    st = taught(alert_seconds=1.5)
    show(st, WRONG, t=11.0)
    assert st.alert["kind"] == "different" and st.alarm.active
    show(st, GOOD, t=12.0)
    assert st.lot["ok"] == 6 and st.alarm.active          # nobody tapped OK, books are still checked
    time.sleep(1.8)
    assert st.alert is None and not st.alarm.active
    show(st, GOOD, dx=600, t=13.0)                        # one single cut-off book is enough now
    assert st.alert["kind"] == "partial" and st.alarm.active
    time.sleep(0.9)
    show(st, WRONG, t=14.0)                               # a new alert has its own full time
    time.sleep(0.9)
    assert st.alert["kind"] == "different" and st.alarm.active
    time.sleep(0.9)
    assert st.alert is None and not st.alarm.active
    assert st.divert.asked == [11.0, 13.0, 14.0]          # one signal for each bad book, none for good ones
    assert (st.lot["ok"], st.lot["alerts"], st.lot["partial"]) == (6, 2, 1)


def soon(check) -> bool:
    """Give the station's own timer a moment, however busy this computer is."""
    end = time.monotonic() + 3
    while not check() and time.monotonic() < end:
        time.sleep(0.01)
    return check()


def running() -> Inspector:
    """A running lot that only gets sensor signals (no photos), with slow books of 2 seconds. The
    times are made up, so nothing here depends on the speed of the computer."""
    st = station(alert_seconds=0)
    st.cfg.values["sensor"].update(max_pulse_ms=1000, jam_ms=9000, second_signal=0)
    st.capture_q.put_nowait = lambda trig: None
    st.start_lot("J1", "Atlas", "", "page")
    for _ in range(6):                  # the fixed max_pulse_ms is far too short for these books
        book(st, 2.0)
    st.state = "running"
    return st


def book(st, seconds):
    """Sensor covered for this long, noticed only at its end."""
    t = time.monotonic()
    st.on_book_start(t)
    st.on_book_end(t + seconds)
    return t


def covered(st, seconds):
    """Sensor covered since this long, and still covered."""
    t = time.monotonic() - seconds
    st.on_book_start(t)
    return t


def test_touching_books_are_found_from_the_usual_book():
    st = running()
    book(st, 2.0)
    assert st.alert is None and st.divert.asked == []     # no false "No gap", whatever max_pulse_ms says
    t = book(st, 4.0)
    assert st.alert and st.alert["kind"] == "gap"
    assert len(st.divert.asked) == 1 and abs(st.divert.asked[0] - t - 2.0) < 0.01    # the second book
    st.divert.asked.clear()
    st.acknowledge()
    t = covered(st, 5.5)                                  # three books, found while they still pass
    assert soon(lambda: len(st.divert.asked) == 2), st.divert.asked
    assert np.allclose(st.divert.asked, [t + 2, t + 4], atol=0.01) and st.alert["kind"] == "gap"
    st.on_book_end(t + 6.0)
    assert len(st.divert.asked) == 2                      # not a second time at the end


def test_jam_beeps_until_the_sensor_is_clear():
    st = running()
    st.cfg.values["alarm"]["alert_seconds"] = 0.1
    t = covered(st, 9.5)
    assert soon(lambda: st.alert is not None) and st.alert["kind"] == "jam"
    time.sleep(0.4)
    assert st.alert["kind"] == "jam" and st.alarm.active  # longer than alert_seconds
    st.on_book_end(t + 10)
    assert st.alert is None and not st.alarm.active
    assert np.allclose(st.divert.asked, [t + 8])          # the book that left the sensor at the end
    t = covered(st, 9.5)
    assert soon(lambda: st.alert is not None)
    st.acknowledge()                                      # OK, checked silences it
    time.sleep(0.3)
    assert st.alert is None
    st.on_book_end(t + 10)


def test_a_book_without_a_photo_is_diverted():
    st = taught()
    st._drop({"seq": 9, "t": 77.0}, "checking behind")
    assert st.divert.asked == [77.0]


def test_signal_comes_a_fixed_time_after_the_sensor():
    cfg = {"pin": 22, "delay_ms": 300, "pulse_ms": 60}
    d, seen = DivertSignal(cfg, True), []
    d._write = lambda on: seen.append((time.monotonic(), on))
    t = time.monotonic()
    assert d.schedule(t + 0.15) == 0                      # asked out of order
    assert d.schedule(t) == 0
    time.sleep(0.7)
    on = [x - t for x, state in seen if state]
    off = [x - t for x, state in seen if not state]
    assert len(on) == len(off) == 2
    assert 0 <= on[0] - 0.3 < 0.1 and 0 <= on[1] - 0.45 < 0.1 and off[0] - on[0] >= 0.05, (on, off)
    assert d.schedule(time.monotonic() - 0.5) >= 190      # too late: still sent, and it says so
    time.sleep(0.2)
    assert sum(state for _, state in seen) == 3
    d.close()


def test_offline_start_needs_no_job_number():
    from fastapi import HTTPException

    from app.server import create_app
    from app.workmode import WorkMode

    st, mode = station(), WorkMode()
    app = create_app(st.cfg, st, st.store, None, mode)
    start = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/lot/start")
    mode.mode = "online"
    try:
        start({"mode": "page"})
        raise AssertionError("online must ask for a job")
    except HTTPException as e:
        assert e.status_code == 400
    mode.mode = "offline"
    for _ in range(2):          # the second lot within a minute has the same name, but learns anew
        start({"mode": "page"})
        assert st.state == "teaching" and st.lot["job_no"].startswith("Offline ")
        for _ in range(5):
            show(st, GOOD)
        assert st.state == "running"
    name = st.lot["job_no"]
    start({"job_no": name, "mode": "page"})               # picked from the list: its photos are used again
    assert st.state == "running" and st.lot["job_no"] == name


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
