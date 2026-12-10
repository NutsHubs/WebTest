"""Start and stop the local auto-ack process from the website."""

import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

from . import status


logger = logging.getLogger(__name__)


def get_state():
    """Возвращает словарь для сайта с отображаемым состоянием state и признаком активности active."""
    # Сопоставляем блокировку живого процесса, запрос остановки и сохранённый статус.
    # Например, запись running после завершения процесса отображается как error.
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
    """Запускает процесс при enabled=True или запрашивает остановку при False.

    Возвращает текущее состояние для сайта.
    """
    # Выполняем веб-запросы запуска и остановки по одному, чтобы они не пересекались.
    with status.exclusive_lock(status.CONTROL_LOCK):
        if status.process_active():
            if not enabled:
                # Рабочий процесс заметит файл и завершится при очередной проверке.
                status.STOP_FILE.touch()
        elif enabled:
            # Перед запуском убираем оставшийся файл запроса остановки.
            status.STOP_FILE.unlink(missing_ok=True)
            launch()
        else:
            status.write_status("stopped")
        return get_state()


def python_executable():
    """Возвращает путь или имя команды Python для запуска фонового процесса.

    Если встроенный интерпретатор сообщает путь к uWSGI, ищет Python в sys.prefix.
    """
    # Сначала используем путь из окружения, затем исполняемый файл текущего Python.
    configured = os.environ.get("MSGPROVE_PYTHON")
    if configured:
        return configured
    if sys.executable and Path(sys.executable).name.lower().startswith("python"):
        return sys.executable

    # An embedded interpreter can report the application hosting it (for example uWSGI).
    binary_dir = Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")
    major, minor = sys.version_info[:2]
    names = ("python.exe",) if os.name == "nt" else (f"python{major}.{minor}", "python3", "python")
    for name in names:
        candidate = binary_dir / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise FileNotFoundError(f"Python не найден в {binary_dir}. Укажите путь в MSGPROVE_PYTHON.")


def launch():
    """Запускает cks_notices.py auto-ack и проверяет, что процесс захватил блокировку запуска."""
    # В Windows запускаем без консольного окна, в Linux и других POSIX-системах —
    # в отдельном сеансе.
    detach = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    try:
        # Пишем stderr дочернего процесса в общий журнал автоподтверждения.
        stderr = status.ERROR_LOG.open("ab")
    except OSError:
        logger.exception("Не удалось открыть журнал автоподтверждения %s", status.ERROR_LOG)
        stderr = None
    interpreter = None
    try:
        interpreter = python_executable()
        command = [interpreter, str(Path(__file__).with_name("cks_notices.py")), "auto-ack"]
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=stderr, **detach,
        )
    except OSError:
        logger.exception("Не удалось запустить автоподтверждение через %s", interpreter or "Python")
        status.write_status("blocked")
        return
    finally:
        if stderr is not None:
            stderr.close()

    # Даём процессу до двух секунд на захват блокировки запуска.
    # Проверяем состояние каждые 20 мс.
    deadline = monotonic() + 2
    while monotonic() < deadline:
        returncode = process.poll()
        if returncode is not None:
            if not status.process_active():
                logger.error("Процесс автоподтверждения завершился при запуске с кодом %s", returncode)
                status.write_status("blocked")
            return
        if status.process_active():
            # Дожидаемся завершения дочернего процесса в фоновом потоке.
            Thread(target=process.wait, daemon=True).start()
            return
        sleep(0.02)
    # A child still booting must not start after a subsequent Stop request.
    process.kill()
    process.wait()
    logger.error("Процесс автоподтверждения не захватил блокировку запуска за 2 секунды")
    status.write_status("blocked")
