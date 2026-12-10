"""Share auto-ack state and stop requests across processes."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import tempfile


STATUS_FILE = Path(__file__).resolve().with_name("msgprove.status")
ERROR_LOG = STATUS_FILE.with_suffix(".log")
RUN_LOCK = STATUS_FILE.with_suffix(".run.lock")
CONTROL_LOCK = STATUS_FILE.with_suffix(".control.lock")
STOP_FILE = STATUS_FILE.with_suffix(".stop")


class LockBusy(Exception):
    pass


@contextmanager
def exclusive_lock(path):
    with path.open("a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise LockBusy from exc
        yield


def process_active():
    try:
        with exclusive_lock(RUN_LOCK):
            return False
    except LockBusy:
        return True


def read_status():
    try:
        return STATUS_FILE.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return "stopped"


def write_status(state):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="ascii", dir=STATUS_FILE.parent, delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(state + "\n")
            file.close()
            os.replace(temporary, STATUS_FILE)
        finally:
            temporary.unlink(missing_ok=True)
