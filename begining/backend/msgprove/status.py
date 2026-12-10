"""Share auto-ack state and stop requests across processes."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import tempfile


# Последнее состояние автоподтверждения.
STATUS_FILE = Path(__file__).resolve().with_name("msgprove.status")
# Общий журнал ошибок автоподтверждения и запуска.
ERROR_LOG = STATUS_FILE.with_suffix(".log")
# Блокировка на всё время работы. По её захвату сайт определяет, запущен ли процесс.
RUN_LOCK = STATUS_FILE.with_suffix(".run.lock")
# Блокировка на время обработки запроса запуска или остановки с сайта.
CONTROL_LOCK = STATUS_FILE.with_suffix(".control.lock")
# Файл запроса остановки. Рабочий процесс проверяет время его изменения.
STOP_FILE = STATUS_FILE.with_suffix(".stop")


class LockBusy(Exception):
    pass


@contextmanager
def exclusive_lock(path):
    """Захватывает файловую блокировку на время блока with.

    При занятой блокировке сразу поднимает LockBusy.
    """
    # Пытаемся захватить блокировку без ожидания. Закрытие файла освобождает её.
    with path.open("a+b") as file:
        try:
            # В Windows блокируем первый байт, в POSIX-системах — файл через flock.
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
    """Возвращает True, если блокировка запуска удерживается."""
    # Проверяем блокировку, поскольку сам файл остаётся на диске после завершения.
    try:
        with exclusive_lock(RUN_LOCK):
            return False
    except LockBusy:
        return True


def read_status():
    """Читает последнее сохранённое состояние или возвращает stopped, если файла нет."""
    # До первой записи состояния считаем автоподтверждение остановленным.
    try:
        return STATUS_FILE.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return "stopped"


def write_status(state):
    """Атомарно записывает новое состояние в файл статуса."""
    # Сначала записываем состояние во временный файл рядом с целевым.
    # Атомарная замена позволяет читателю получить целую запись.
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
