"""Start and stop the local auto-ack process from the website."""

import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

from . import status


def get_state():
    active = status.process_active()
    stop_requested = active and status.STOP_FILE.exists()
    state = status.read_status()
    if active and (stop_requested or state == "stopping"):
        state = "stopping"
    elif state == "blocked" or (not active and state in {"starting", "running"}):
        state = "error"
    elif not active:
        state = "stopped"
    elif state != "running":
        state = "starting"
    return {"state": state, "active": active}


def set_enabled(enabled):
    with status.exclusive_lock(status.CONTROL_LOCK):
        if status.process_active():
            if not enabled:
                status.STOP_FILE.touch()
        elif enabled:
            status.STOP_FILE.unlink(missing_ok=True)
            launch()
        else:
            status.write_status("stopped")
        return get_state()


def launch():
    command = [sys.executable, str(Path(__file__).with_name("cks_notices.py")), "auto-ack"]
    detach = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **detach,
        )
    except OSError:
        status.write_status("blocked")
        return

    deadline = monotonic() + 2
    while monotonic() < deadline:
        if process.poll() is not None:
            if not status.process_active():
                status.write_status("blocked")
            return
        if status.process_active():
            Thread(target=process.wait, daemon=True).start()
            return
        sleep(0.02)
    # A child still booting must not start after a subsequent Stop request.
    process.kill()
    process.wait()
    status.write_status("blocked")
