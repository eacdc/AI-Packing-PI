"""Comparing only the book (matching.book_area), on pages bigger than the view with bright
things fixed beside the belt, like the first plant photos. Run: python tests/test_book_area.py"""
import sys
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import DEFAULTS  # noqa: E402
from app.matcher import PageMatcher, TeachError, find_book  # noqa: E402
from app.mock import NORMAL, render_page  # noqa: E402

CFG = dict(DEFAULTS["matching"], book_area=True)
TITLE = ("A Comprehensive", "Primary School", "Atlas UGANDA")
SAME_SERIES = ("A Comprehensive", "Primary School", "Maths KENYA")
OTHER = ("Physics", "for all", "Grade 9")
SHIFTS = [0, 64, 128, -64, -128]    # up to 10% of the photo, either way
FAR = [256, -256]                   # 20%: a good part of the page is outside the photo


@lru_cache(maxsize=None)
def page(title: tuple, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    p = np.full((1000, 1150), 215, np.uint8)
    for i, line in enumerate(title):
        cv2.putText(p, line, (150, 200 + i * 130), cv2.FONT_HERSHEY_TRIPLEX, 2.6, 130, 6)
    for i in range(9):
        text = "".join(rng.choice(list("abcdefghijklmnop  "), 45))
        cv2.putText(p, text, (150, 640 + i * 32), cv2.FONT_HERSHEY_SIMPLEX, 0.7, 110, 2)
    for i in range(12):
        cv2.rectangle(p, (10, 60 + i * 75), (30, 95 + i * 75), int(rng.integers(0, 120)), -1)
    return p


def shot(p: np.ndarray, dx: int = 0, seed: int = 0) -> np.ndarray:
    """The page dx pixels along the belt; the things beside the belt stay where they are."""
    rng = np.random.default_rng(seed)
    f = np.full((800, 1280), 35, np.uint8)
    f[60:260, 0:60] = 235
    f[420:640, 0:75] = 235
    cv2.circle(f, (100, 330), 14, 150, -1)
    M = cv2.getRotationMatrix2D((575, 500), float(rng.uniform(-1, 1)), 1.0)
    M[:, 2] += (150 + dx + int(rng.integers(-8, 9)), -90 + int(rng.integers(-6, 7)))
    on = cv2.warpAffine(np.full_like(p, 255), M, (1280, 800)) > 127
    f = np.where(on, cv2.warpAffine(p, M, (1280, 800), borderValue=215), f).astype(np.float32)
    f = f * float(rng.uniform(0.9, 1.05)) + rng.normal(0, 8, f.shape)
    return np.clip(f, 0, 255).astype(np.uint8)


@lru_cache(maxsize=None)
def taught(book_area: bool = True) -> PageMatcher:
    m = PageMatcher(dict(CFG, book_area=book_area))
    report = m.build([shot(page(TITLE), 0, s) for s in range(5)])
    assert m.book_area == book_area, report
    return m


def test_shifted_book_passes():
    for dx in SHIFTS:
        for s in range(4):
            r = taught().check(shot(page(TITLE), dx, 1000 + s))
            assert r.same, (dx, r)


def test_far_shifted_books():
    """Some of the page is missing here: Good or Not fully seen will do, but never a false alarm;
    and a wrong book is never Good."""
    for dx in FAR:
        for s in range(4):
            r = taught().check(shot(page(TITLE), dx, 1000 + s))
            assert r.same or r.partial, (dx, r)
            for title, seed in ((SAME_SERIES, 1), (OTHER, 5)):
                r = taught().check(shot(page(title, seed), dx, 1200 + s))
                assert not r.same, (title, dx, r)


def test_brighter_and_darker_photos():
    """The light changes after teaching: the whole book is still found and passes."""
    def lit(img, k):
        return np.clip(img.astype(np.float32) * k, 0, 255).astype(np.uint8)

    m = PageMatcher(CFG)
    m.build([lit(shot(page(TITLE), 0, s), 0.93) for s in range(5)])
    for k in (0.8, 0.9, 1.0, 1.1, 1.2):
        for s in range(3):
            r = m.check(lit(shot(page(TITLE), 32, 1500 + s), k))
            assert r.same, (k, r)
            r = m.check(lit(shot(page(OTHER, 5), 32, 1600 + s), k))
            assert not r.same and not r.partial, (k, r)


def test_book_is_found_whole_or_not_at_all():
    """Half a book found because of the light would be called cut off."""
    for seed in range(4):
        photo = render_page(*NORMAL, shot_seed=seed).astype(np.float32)      # with camera noise
        photo = np.clip(photo * 246 / np.median(photo[photo > 150]), 0, 255).astype(np.uint8)
        img = cv2.resize(photo, (640, 400), interpolation=cv2.INTER_AREA)
        full = int(find_book(img, 240).sum())
        for taught_at in range(196, 256, 2):       # the paper's brightness on the day it was taught
            book = find_book(img, taught_at, whole=False)
            assert book is None or book.sum() > 0.9 * full, (seed, taught_at, int(book.sum()), full)


def test_whole_photo_compare_false_alarms_on_a_shift():
    """Why book_area exists: the old way calls the same book different when it lies 10% further on."""
    assert not taught(False).check(shot(page(TITLE), 128, 1000)).same


def test_cut_book_is_not_fully_seen():
    for dx in (512, 640, -640):
        for s in range(4):
            r = taught().check(shot(page(TITLE), dx, 1100 + s))
            assert r.partial and not r.same and r.seen < 0.7, (dx, r)


def test_wrong_books_alert_when_shifted():
    for title, seed in ((SAME_SERIES, 1), (OTHER, 5)):
        for dx in SHIFTS:
            for s in range(4):
                r = taught().check(shot(page(title, seed), dx, 1200 + s))
                assert not r.same and not r.partial, (title, dx, r)


def test_cut_wrong_book_is_never_good():
    for title, seed in ((SAME_SERIES, 1), (OTHER, 5)):
        for dx in (512, 640, -640):
            assert not taught().check(shot(page(title, seed), dx, 1300)).same, (title, dx)


def test_cut_book_while_teaching_is_rejected():
    m = PageMatcher(CFG)
    try:
        m.build([shot(page(TITLE), 512 if s == 2 else 0, s) for s in range(5)])
    except TeachError as e:
        assert "Book 3 was cut off" in str(e), e
    else:
        raise AssertionError("teaching with a cut book should fail")


def test_dark_cover_falls_back_to_whole_photo():
    dark = (page(TITLE) // 5).astype(np.uint8)      # darker than the belt, nothing stands out
    m = PageMatcher(CFG)
    images = [shot(dark, 0, s) for s in range(5)]
    assert find_book(cv2.resize(images[0], (640, 400))) is None
    assert m.build(images)["compared"] == "whole photo"
    assert m.check(shot(dark, 0, 50)).seen == 1.0


def test_station_counts_cut_books_apart():
    """Cut books: not good, not an alert; five in a row raise one; they never hide a wrong book."""
    import sqlite3
    import tempfile
    import time

    from app.alarm import Alarm
    from app.config import Config
    from app.inspector import Inspector
    from app.store import Store

    cfg = Config(Path(__file__).resolve().parent.parent / "config.yaml")
    assert cfg["matching"]["book_area"] is True
    cfg.values["matching"] = dict(CFG)      # not this PC's own touchscreen settings
    cfg.values["alarm"]["alert_seconds"] = 0                # an alert stays until it is looked at here
    cfg.values["trial"]["record"] = False
    cfg.data_dir = Path(tempfile.mkdtemp())
    db = sqlite3.connect(cfg.data_dir / "inspector.db")   # a database from before the new counter
    db.execute("CREATE TABLE lots (id INTEGER PRIMARY KEY, job_no TEXT, job_name TEXT, client TEXT, mode TEXT,"
               " started TEXT, ended TEXT, ok INTEGER DEFAULT 0, alerts INTEGER DEFAULT 0)")
    db.commit()
    db.close()
    store = Store(cfg.data_dir)
    st = Inspector(cfg, None, store, Alarm({}, True))
    seq = 0

    def run(p, dx, count=1):
        nonlocal seq
        for _ in range(count):
            seq += 1
            st.handle_photo(shot(p, dx, 2000 + seq), {"seq": seq, "t": time.monotonic(), "end": None})
        return st.lot["ok"], st.lot["alerts"], st.lot["partial"]

    st.start_lot("J1", "Atlas", "", "page")
    good, wrong = page(TITLE), page(SAME_SERIES)
    assert run(good, 0, 5) == (5, 0, 0) and st.state == "running", st.message
    assert run(good, 100, 3) == (8, 0, 0)
    assert run(good, 600, 4) == (8, 0, 4) and st.alert is None, st.alert
    assert run(good, 0) == (9, 0, 4)                       # a good book ends the run of cut ones
    assert run(good, 600, 4) == (9, 0, 8) and st.alert is None
    assert run(good, 600) == (9, 0, 9) and st.alert["kind"] == "partial"
    assert run(wrong, 0) == (9, 1, 9) and st.alert["kind"] == "different"
    odd = st.alert["image"]
    run(good, 600, 5)
    assert st.alert["kind"] == "different" and st.alert["image"] == odd and st.alert["count"] == 3
    st.stop_lot()
    lot = store.recent_lots()[0]
    assert (lot["ok"], lot["alerts"], lot["partial"]) == (9, 1, 14), lot
    assert len(store.lot_alerts(lot["id"])) == 15


if __name__ == "__main__":
    if "-v" in sys.argv:
        for name, t, seed in (("same", TITLE, 1), ("same series", SAME_SERIES, 1), ("other", OTHER, 5)):
            for dx in (0, 64, 128, 256, 384, 512, 640, 768, -128, -256, -384, -512, -640, -768):
                r = taught().check(shot(page(t, seed), dx, 3000))
                verdict = "GOOD" if r.same else "NOT FULLY SEEN" if r.partial else "DIFFERENT"
                print(f"{name:12s} {dx / 12.8:5.0f}%  {verdict:15s} seen {r.seen:.2f}  points {r.inliers}/{r.inlier_threshold}"
                      f"  patch {r.diff_patch}/{r.diff_threshold}  {r.ms} ms")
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
