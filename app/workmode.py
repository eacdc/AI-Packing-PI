"""Online / offline: the screen asks each time the station starts.

Online:  job search and packing-slip labels come from the ERP (needs internet).
Offline: nothing goes to the internet. Jobs are picked from this station's own past lots, and the
         packing station uses the label lists it saved the last time each job was loaded online.
Checking books never needs the internet, so it works the same in both.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException

log = logging.getLogger("workmode")
MODES = ("online", "offline")


class WorkMode:
    def __init__(self):
        self.mode: str | None = None   # None until someone picks on the screen (works as online)

    @property
    def offline(self) -> bool:
        return self.mode == "offline"


class OfflineError(RuntimeError):
    pass


class ModeAwareErp:
    """The ERP client, but offline it never connects. Online it keeps a copy of each job's label
    list, so packing can go on offline with jobs that were loaded online before."""

    def __init__(self, erp, mode: WorkMode, cache_dir: Path):
        self.erp, self.mode, self.cache_dir = erp, mode, Path(cache_dir)

    def _cache(self, job_no: str) -> Path:
        return self.cache_dir / f"boxes_{re.sub(r'[^A-Za-z0-9_-]', '_', job_no)}.json"

    def search_jobs(self, text: str, limit: int = 20) -> list[dict]:
        if self.mode.offline:
            raise OfflineError("Offline: the ERP is not used")
        return self.erp.search_jobs(text, limit)

    def box_list(self, job_no: str) -> list[dict]:
        path = self._cache(job_no)
        if self.mode.offline:
            if not path.is_file():
                raise ValueError(f"Offline: the label list of {job_no} was never loaded here. "
                                 "Choose Online once to load it.")
            return json.loads(path.read_text(encoding="utf-8"))
        rows = self.erp.box_list(job_no)
        if rows:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(rows), encoding="utf-8")
                tmp.replace(path)
            except OSError:
                log.exception("could not save the label list of %s for offline use", job_no)
        return rows

    def box_items(self, barcode: int) -> list[dict]:
        if self.mode.offline:
            raise OfflineError("Offline: a new label cannot be looked up")
        return self.erp.box_items(barcode)


def add_mode_routes(app: FastAPI, mode: WorkMode) -> None:
    @app.get("/api/work-mode")
    def get_mode():
        return {"mode": mode.mode}

    @app.post("/api/work-mode")
    def set_mode(body: dict = Body(...)):
        value = body.get("mode")
        if value not in MODES:
            raise HTTPException(400, "mode must be online or offline")
        if value != mode.mode:
            log.info("work mode: %s", value)
        mode.mode = value
        return {"mode": mode.mode}
