"""Publish changes in the local auto-ack status over a shared WSGI stream."""

import json
from threading import Condition, Thread

from .service import get_state


# Интервал опроса состояния в секундах.
STATUS_INTERVAL = 1
# Через столько секунд без изменений отправляем SSE-комментарий keep-alive.
KEEP_ALIVE_INTERVAL = 20


class StatusEvents:
    def __init__(self):
        """Создаёт общее состояние для подписчиков и фонового потока опроса."""
        # Condition защищает общее событие и счётчик подписчиков.
        # Номер версии позволяет каждому клиенту получить обновление один раз.
        self._condition = Condition()
        self._subscribers = 0
        self._watcher = None
        self._event = None
        self._revision = 0

    def stream(self):
        """Генерирует SSE-события статуса и keep-alive для одного клиента."""
        with self._condition:
            # Один поток читает состояние для всех SSE-клиентов в этом WSGI-процессе.
            if self._watcher is None:
                self._watcher = Thread(target=self._watch, name="msgprove-status", daemon=True)
                self._watcher.start()
            self._subscribers += 1

        try:
            last_revision = None
            while True:
                with self._condition:
                    changed = self._condition.wait_for(
                        lambda: self._event is not None and self._revision != last_revision,
                        timeout=KEEP_ALIVE_INTERVAL,
                    )
                    if changed:
                        chunk = self._event
                        last_revision = self._revision
                    else:
                        chunk = ": keep-alive\n\n"
                # Отдаём данные после выхода из блокировки, чтобы медленный клиент
                # не задерживал опрос и рассылку остальным.
                yield chunk
        # При закрытии последней подписки очищаем событие и будим поток опроса для выхода.
        finally:
            with self._condition:
                self._subscribers -= 1
                if self._subscribers == 0:
                    self._event = None
                    self._condition.notify_all()

    def _watch(self):
        """Публикует изменения статуса, пока есть SSE-подписчики."""
        while True:
            with self._condition:
                if self._subscribers == 0:
                    self._watcher = None
                    return

            # Читаем состояние вне блокировки, чтобы не задерживать SSE-клиентов.
            try:
                state = get_state()
            except (OSError, UnicodeError):
                state = {"state": "unavailable", "active": False}
            event = f"event: status\ndata: {json.dumps(state)}\n\n"

            with self._condition:
                # Будим подписчиков только при изменении состояния.
                if self._subscribers and event != self._event:
                    self._event = event
                    self._revision += 1
                    self._condition.notify_all()
                self._condition.wait_for(lambda: self._subscribers == 0, timeout=STATUS_INTERVAL)


# Общий экземпляр для обработчиков SSE в одном процессе сайта.
status_events = StatusEvents()
