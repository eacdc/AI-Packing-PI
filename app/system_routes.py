"""Restart / shut down the Pi from the touchscreen (Settings), so nobody pulls the power on a running Pi."""
from __future__ import annotations

import logging
import os
import subprocess
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request

log = logging.getLogger("system")

COMMANDS = {"reboot": ["sudo", "-n", "systemctl", "reboot"],
            "poweroff": ["sudo", "-n", "systemctl", "poweroff"]}
LOCAL = {"127.0.0.1", "::1", "localhost"}


def add_system_routes(app: FastAPI, cfg, stop, alarm=None) -> None:
    """stop(): ends the running lot / session so its counts are saved first. alarm: the buzzer."""

    @app.post("/api/system/{action}")
    def system(action: str, request: Request):
        if action not in COMMANDS:
            raise HTTPException(404)
        # Only the Pi's own screen may do this, not any PC on the office network.
        if request.client is None or request.client.host not in LOCAL:
            raise HTTPException(403, "Restart and shut down work only on the station's own screen.")
        if not cfg["mock"]:
            try:  # `sudo -l <cmd>` only asks whether the command is allowed without a password
                subprocess.run(["sudo", "-n", "-l", *COMMANDS[action][2:]], check=True, timeout=5, capture_output=True)
            except Exception:
                raise HTTPException(500, "The station may not restart the Pi: run bash scripts/install.sh again.")
        stop()
        if cfg["mock"]:
            log.info("mock run: would %s the Pi now", action)
            return {"ok": True, "mock": True}
        log.warning("%s requested from the touchscreen", action)
        # Answer the screen first, then go down.
        threading.Timer(1.0, lambda: subprocess.run(COMMANDS[action], check=False)).start()
        return {"ok": True, "mock": False}

    @app.post("/api/alarm/test")
    def alarm_test():
        """Settings > Test buzzer: the buzzer output goes on for 5 seconds."""
        if alarm is None or alarm.pin is None:
            raise HTTPException(400, "No buzzer pin set (config.yaml, alarm: buzzer_pin).")
        if alarm.active:
            return {"ok": False, "pin": alarm.pin, "message": "An alert is beeping already: tap OK, checked first."}
        alarm.test(5)
        return {"ok": True, "pin": alarm.pin, "mock": alarm.dev is None}

    @app.post("/api/window/minimize")
    def minimize(request: Request):
        """Hide the station screen to use the desktop. The station keeps checking books;
        tap Book Inspector in the taskbar (or the menu) to bring it back."""
        if request.client is None or request.client.host not in LOCAL:
            raise HTTPException(403, "Minimize works only on the station's own screen.")
        if cfg["mock"]:
            log.info("mock run: would minimize the screen now")
            return {"ok": True, "mock": True}
        env = wayland_env()
        for app_id in KIOSK_APP_IDS:
            try:
                done = subprocess.run(["wlrctl", "toplevel", "minimize", f"app_id:{app_id}"],
                                      env=env, timeout=5, capture_output=True)
            except FileNotFoundError:
                raise HTTPException(500, "Minimize needs wlrctl: run bash scripts/install.sh again. "
                                         "Until then press Alt+Tab.")
            if done.returncode == 0:
                return {"ok": True, "mock": False}
        log.warning("minimize failed: %s", done.stderr.decode(errors="replace").strip())
        raise HTTPException(500, "Could not minimize. Press Alt+Tab to reach the desktop.")


# The kiosk window (scripts/kiosk.sh starts Chromium with --class=book-inspector-kiosk); the plain
# Chromium names are only tried if that one is not found (an older kiosk start line).
KIOSK_APP_IDS = ("book-inspector-kiosk", "chromium", "chromium-browser")


def wayland_env() -> dict:
    """The service runs outside the desktop session; point wlrctl at the desktop's display."""
    env = dict(os.environ)
    run_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = run_dir
    if not env.get("WAYLAND_DISPLAY"):
        sockets = sorted(p.name for p in Path(run_dir).glob("wayland-*") if not p.name.endswith(".lock"))
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    return env
