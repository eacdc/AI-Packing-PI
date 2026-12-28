"""Conveyor station: every book is compared with the lot's references; a different title raises an alert."""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque

import numpy as np

from .matcher import PageMatcher, TeachError, ignore_boxes
from .station import PhotoStation

log = logging.getLogger("inspector")

LATE_MS = 40    # a photo taken this long after its moment is mentioned in the message

MODES = {"page": "Without cover", "cover": "With cover"}


class Inspector(PhotoStation):
    def __init__(self, cfg, camera, store, alarm, divert=None):
        self.state = "idle"          # idle | teaching | running | teach_failed
        self.message = "Tap Start lot to begin."
        self.lot: dict | None = None
        self.matcher: PageMatcher | None = None
        self.teach_images: list[np.ndarray] = []
        self.alert: dict | None = None
        self.ref_photo: np.ndarray | None = None
        self.ref_version = 0
        self._partial_run = 0        # books in a row that were not fully in the photo
        self._book_times: deque[float] = deque(maxlen=500)
        self._spacing: deque[float] = deque(maxlen=15)   # seconds from book to book, lately
        self._last_start: float | None = None
        self._early_books = 0        # signals in a row that came early but were whole books
        self._pulses: deque[float] = deque(maxlen=15)    # seconds a book covers the sensor, lately
        self._cover: dict | None = None     # the time the sensor is covered now (see _watch_cover)
        self._alert_n = 0
        self.divert = divert         # DivertSignal, or None
        super().__init__(cfg, camera, store, alarm)

    # ---- one book, one signal ----------------------------------------------

    def on_signal(self, t: float) -> dict | None:
        """The books come at an even pace, so a signal much too soon after the last book is that same
        book again: the sensor lost it for a moment (dark print, a curled edge) and saw it once more.

        Far too soon (under 0.3 of the usual time): surely the same book, no photo.
        Rather soon: the photo decides in _check(). A real book lies in its usual place; the same
        book again has moved on and is cut off."""
        limit = float(self.cfg["sensor"].get("second_signal") or 0)
        last, cur = self._last_start, self._current
        if cur and cur["end"] is not None and \
                (cur["end"] - cur["t"]) * 1000 < self.cfg["sensor"]["min_pulse_ms"]:
            last = None      # that was a noise blip, not a book
        gap = t - last if last is not None else None
        usual = float(np.median(self._spacing)) if len(self._spacing) >= 8 else None
        if limit and gap is not None and usual:
            if gap < 0.3 * usual:
                self._same_book_again(gap, usual)
                return None
            if gap < limit * usual:
                return {"early": (gap, usual)}      # _last_start stays with the book before
        self._last_start = t
        if gap is not None and gap < (2 * usual if usual else 5.0):    # not a stop of the line
            self._spacing.append(gap)
        return {}

    def _same_book_again(self, gap: float, usual: float) -> None:
        lot = self.lot
        if lot is None or self.state != "running":
            return
        with self.lock:
            lot["repeats"] += 1
        self.record_event("second_signal", gap_ms=round(gap * 1000), usual_ms=round(usual * 1000))
        log.info("second sensor signal for the same book ignored (%.0f ms after it, books come every %.0f ms)",
                 gap * 1000, usual * 1000)

    # ---- photo handling --------------------------------------------------

    def on_pulse_end(self, pulse_ms: float) -> None:
        if self.lot and pulse_ms >= self.cfg["sensor"]["min_pulse_ms"] and "early" not in self._current:
            self._pulses.append(pulse_ms / 1000)

    # ---- sensor covered too long: touching books, or a jam -----------------

    def on_book_start(self, t: float) -> None:
        super().on_book_start(t)
        with self.lock:
            self._cover = {"t": t, "extra": 0, "jam": False, "timer": None, **self._cover_limits()}
            self._watch_cover(self._cover)

    def on_book_end(self, t: float) -> None:
        with self.lock:
            cover, self._cover = self._cover, None
            if cover:
                if cover["timer"]:
                    cover["timer"].cancel()
                if cover["jam"]:
                    self._jam_over(cover, t)
                else:
                    self._touching(cover, t - cover["t"])    # normally done by the timer already
        super().on_book_end(t)

    def _cover_limits(self) -> dict:
        """book: seconds one book covers the sensor; limit: longer than this is more than one book."""
        sensor = self.cfg["sensor"]
        factor = float(sensor["gap_factor"] or 0)
        if factor and len(self._pulses) >= 5:
            book = float(np.median(self._pulses))
            return {"book": book, "limit": factor * book}
        limit = sensor["max_pulse_ms"] / 1000
        return {"book": limit / (factor or 1.5), "limit": limit}

    def _watch_cover(self, cover: dict) -> None:
        """Look again when the next touching book, or the jam, would be certain."""
        jam = self.cfg["sensor"]["jam_ms"] / 1000
        due = cover["t"] + min(cover["limit"] + cover["extra"] * cover["book"], jam)
        # 30 ms more, so an end signal that is just being handled comes first
        cover["timer"] = threading.Timer(max(0.0, due + 0.03 - time.monotonic()), self._still_covered, (cover,))
        cover["timer"].daemon = True
        cover["timer"].start()

    def _still_covered(self, cover: dict) -> None:
        with self.lock:
            if self._cover is not cover:
                return      # the sensor is clear again
            seconds = time.monotonic() - cover["t"]
            if seconds >= self.cfg["sensor"]["jam_ms"] / 1000:
                cover["jam"] = True
                if self.state == "running":
                    self.record_event("jam", seq=self._seq)
                    self._raise_alert("jam", "Sensor blocked",
                                      "The sensor has been covered too long: a jam, or the belt stopped with a "
                                      "book in front of it. It beeps until the sensor is clear.")
                return
            self._touching(cover, seconds)
            self._watch_cover(cover)

    def _touching(self, cover: dict, seconds: float) -> None:
        """Only the first of touching books gets a photo. The others are not checked: divert them."""
        while seconds > cover["limit"] + cover["extra"] * cover["book"]:
            cover["extra"] += 1
            if self.state != "running":
                continue
            late = self._divert(cover["t"] + cover["extra"] * cover["book"], "no gap")
            if cover["extra"] == 1:
                self.record_event("gap", seq=self._seq, pulse_ms=round(seconds * 1000, 1))
                self._raise_alert("gap", "No gap between books",
                                  "Books are touching, so only the first of them was checked." + late)

    def _jam_over(self, cover: dict, t: float) -> None:
        if self.state == "running":
            self._divert(t - cover["book"], "jam")      # the book that leaves the sensor now
        if self.alert and self.alert["kind"] == "jam":
            self.alert = None
            self._changed()

    # ---- books for the other conveyor --------------------------------------

    def _divert(self, sensor_t: float, why: str) -> str:
        """Pulse for a book that reached the sensor at sensor_t. Returns a note if it comes too late."""
        if self.divert is None:
            return ""
        late = self.divert.schedule(sensor_t)
        self.record_event("divert", why=why, late_ms=late)
        log.info("divert signal: %s%s", why, f", {late} ms late" if late else "")
        return f" (divert signal {late} ms late)" if late else ""

    def on_dropped(self, trig: dict) -> None:
        if self.state == "running":
            self._divert(trig["t"], "no photo")         # not checked, so not good

    def handle_photo(self, photo: np.ndarray, trig: dict) -> None:
        if self.state == "teaching":
            if trig.get("early"):
                return      # perhaps the same book again: never learn from it
            self.record(trig, photo, "teach")
            self._teach_step(photo)
        elif self.state == "running":
            self._check(photo, trig)

    def photo_for(self, which: str) -> np.ndarray | None:
        return self.latest_photo if which == "last" else self.ref_photo

    def preview_blocked(self) -> str | None:
        # The preview takes camera frames and CPU, so it never runs beside a lot.
        return "Stop the lot to use the live preview." if self.lot else None

    # ---- teaching and checking -------------------------------------------

    def _teach_step(self, photo: np.ndarray) -> None:
        need = self.cfg["matching"]["reference_count"]
        with self.lock:
            if self.lot is None:
                return
            self.teach_images.append(photo)
            have = len(self.teach_images)
            self.message = f"Learning this title: {have} of {need} books. Run only good books of this job."
            if have == 1:
                self._set_ref_photo(photo)
            if have < need:
                return
            images = list(self.teach_images)
        try:
            report = self._build_matcher(images)
        except TeachError as e:
            with self.lock:
                self.state, self.message = "teach_failed", str(e)
                self.teach_images = []
            self.store.add_event(self.lot["id"], "teach_failed", str(e))
            self.record_event("teach_failed", message=str(e))
            return
        self.store.save_refs(self.lot["job_no"], self.lot["mode"], images)
        if self.trial:
            self.trial.refs(self.lot["job_no"], images)
        with self.lock:
            self.lot["ok"] += len(images)
            self.state = "running"
            self.message = "Checking every book."
            self.teach_images = []
        self.store.add_event(self.lot["id"], "info", "Taught", detail=json.dumps(report))
        self.store.update_counts(self.lot["id"], self.lot["ok"], self.lot["alerts"], self.lot["partial"])

    def _build_matcher(self, images: list[np.ndarray]) -> dict:
        matcher = PageMatcher({**self.cfg["matching"], "ignore": ignore_boxes(self.cfg["camera"])})
        report = matcher.build(images)
        with self.lock:
            self.matcher = matcher
        log.info("matcher ready: %s", report)
        return report

    def _check(self, photo: np.ndarray, trig: dict) -> None:
        matcher, lot = self.matcher, self.lot
        if matcher is None or lot is None:
            return  # lot stopped while this photo was queued
        result = matcher.check(photo)
        self.record(trig, photo, "check", **result.to_dict())
        if trig.get("early"):
            if result.partial or not result.found:
                self._same_book_again(*trig["early"])
                return
            self._early_books += 1
            if self._early_books >= 3:       # the line simply runs faster now: learn its pace again
                self._spacing.clear()
                self._early_books = 0
        else:
            self._early_books = 0
        late = trig.get("late_ms") or 0
        if not result.same and late > LATE_MS:
            result.reason += f" (photo taken {late} ms late)"
        if not result.same:
            result.reason += self._divert(trig["t"], "not fully seen" if result.partial else "different")
        with self.lock:
            self._book_times.append(time.monotonic())
            self.last = {"seq": trig["seq"], **result.to_dict()}
            if result.same:
                lot["ok"] += 1
                every = self.cfg["storage"]["save_ok_every"]
                save_sample = every and lot["ok"] % every == 0
            elif result.partial:
                lot["partial"] += 1
                save_sample = False
            else:
                lot["alerts"] += 1
                save_sample = False
        if save_sample:
            self.store.save_photo("samples", photo)
        if result.partial:
            self._not_fully_seen(lot, photo, result)
        else:
            self._partial_run = 0
        if not result.same and not result.partial:
            image = self.store.save_photo("alerts", photo)
            self._raise_alert("different", "Different book!", result.reason, image, result.to_dict())
        self.store.update_counts(lot["id"], lot["ok"], lot["alerts"], lot["partial"])

    def _not_fully_seen(self, lot: dict, photo: np.ndarray, result) -> None:
        """Too much of it is cut off to check: kept in History, and an alert if it keeps happening."""
        image = self.store.save_photo("alerts", photo)
        self._partial_run += 1
        limit = int(self.cfg["matching"]["partial_alert_after"])
        if limit and self._partial_run >= limit:
            self._partial_run = 0
            self._raise_alert("partial", "Not fully seen",
                              result.reason if limit == 1 else
                              f"{limit} books in a row were cut off in the photo, so they are not checked. "
                              "Look at the belt, the gaps and the sensor.", image, result.to_dict())
        else:
            self.store.add_event(lot["id"], "partial", f"Not fully seen: {result.reason}", image,
                                 json.dumps(result.to_dict()))

    def _raise_alert(self, kind: str, title: str, message: str, image: str | None = None,
                     detail: dict | None = None) -> None:
        with self.lock:
            if self.lot is None:
                return
            unacked = (self.alert or {}).get("count", 0) + 1
            shown = self.alert["kind"] if self.alert else None
            if kind != "jam" and (shown == "jam" or shown == "different" and kind != "different"):
                self.alert["count"] = unacked     # the one on the screen matters more
            else:
                self.alert = {"kind": kind, "title": title, "message": message, "image": image,
                              "time": time.strftime("%H:%M:%S"), "count": unacked}
            lot_id = self.lot["id"]
            self._alert_n += 1
            seconds = float(self.cfg["alarm"]["alert_seconds"] or 0)
            if seconds and self.alert["kind"] != "jam":     # a jam stays until the sensor is clear
                timer = threading.Timer(seconds, self._alert_over, (self._alert_n,))
                timer.daemon = True
                timer.start()
        self.store.add_event(lot_id, kind, message, image, json.dumps(detail) if detail else None)
        self._changed()

    def _alert_over(self, n: int) -> None:
        """The alert has beeped long enough. A newer one has its own time."""
        with self.lock:
            if n != self._alert_n or self.alert is None or self.alert["kind"] == "jam":
                return
            self.alert = None
        self._changed()

    def _set_ref_photo(self, photo: np.ndarray) -> None:
        self.ref_photo = photo
        self.ref_version += 1

    # ---- operator actions ------------------------------------------------

    def start_lot(self, job_no: str, job_name: str, client: str, mode: str, reteach: bool = False) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode}")
        if self.lot:
            self.stop_lot()
        lot_id = self.store.start_lot(job_no, job_name, client, mode)
        refs = [] if reteach else self.store.load_refs(job_no, mode)
        crop = self.cfg["camera"]["crop"]
        if refs and crop and any(r.shape != (crop[3], crop[2]) for r in refs):
            log.warning("references of %s/%s were taken with another camera.crop; re-teaching", job_no, mode)
            refs = []
        with self.lock:
            self.lot = {"id": lot_id, "job_no": job_no, "job_name": job_name, "client": client,
                        "mode": mode, "ok": 0, "alerts": 0, "partial": 0, "repeats": 0,
                        "started": time.strftime("%H:%M")}
            self.alert, self.last = None, None
            self._partial_run = 0
            self._book_times.clear()
            self._spacing.clear()
            self._pulses.clear()
            self._last_start, self._early_books = None, 0
            self.ref_photo = None
            self.ref_version += 1
        self.start_trial({"job_no": job_no, "job_name": job_name, "client": client, "mode": mode, "lot_id": lot_id})
        if refs:
            try:
                self._build_matcher(refs)
                if self.trial:
                    self.trial.refs(job_no, refs)
                with self.lock:
                    self._set_ref_photo(refs[0])
                    self.state = "running"
                    self.message = f"Using {len(refs)} saved reference photos. Checking every book."
                self._changed()
                return
            except TeachError:
                log.warning("saved references for %s/%s no longer agree; re-teaching", job_no, mode)
        self._begin_teach()

    def _begin_teach(self) -> None:
        with self.lock:
            self.matcher = None
            self.teach_images = []
            self.state = "teaching"
            need = self.cfg["matching"]["reference_count"]
            self.message = f"Learning this title: run {need} good books of this job."
        self._changed()

    def reteach(self) -> None:
        if self.lot:
            self.alert = None
            self._begin_teach()

    def stop_lot(self) -> None:
        with self.lock:
            lot = self.lot
            self.lot, self.matcher, self.alert = None, None, None
            self.state, self.message = "idle", "Tap Start lot to begin."
        if lot:
            self.store.update_counts(lot["id"], lot["ok"], lot["alerts"], lot["partial"])
            self.store.end_lot(lot["id"])
            self.stop_trial(ok=lot["ok"], alerts=lot["alerts"])
        self._changed()

    def acknowledge(self) -> None:
        with self.lock:
            if self.alert and self.lot:
                self.store.add_event(self.lot["id"], "info", f"Alert acknowledged ({self.alert['kind']})")
            self.alert = None
        self._changed()

    # ---- for the screen --------------------------------------------------

    def books_per_hour(self) -> int:
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self._book_times if now - t <= 60]
        if len(recent) < 2:
            return 0
        return int(round((len(recent) - 1) / max(recent[-1] - recent[0], 1e-3) * 3600))

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "station": self.cfg["station_name"],
                "state": self.state,
                "message": self.message,
                "lot": dict(self.lot) if self.lot else None,
                "mode_label": MODES.get(self.lot["mode"]) if self.lot else None,
                "teach": {"have": len(self.teach_images), "need": self.cfg["matching"]["reference_count"]},
                "alert": dict(self.alert) if self.alert else None,
                "last": dict(self.last) if self.last else None,
                "photo_seq": self.photo_seq if self.latest_photo is not None else None,
                "ref_version": self.ref_version if self.ref_photo is not None else None,
                "rate": self.books_per_hour(),
                "dropped": self.dropped,
                "recording": self.trial is not None,
                "version": self.version,
            }
