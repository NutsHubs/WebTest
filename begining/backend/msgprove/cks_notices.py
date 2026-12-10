#!/usr/bin/env python3
"""Console client for operator notices in CKS Monitor 8.4."""

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import sys
import tempfile
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic, sleep, time_ns
from typing import Optional

if __package__:
    from . import status
else:
    import status


HEADER = struct.Struct("<HIIIB")
AUTH = 1
PING = 2
PONG = 3
ERROR = 4
QUERY_RESULT = 0x0065
NEW_NOTICE = 0x01F6
QUERY = 0x01F7
MARK_READ = 0x01F8
NOTICES_MARKED_READ = 0x01F9
GET_NODE_STATE = 0x0325
NODE_STATE = 0x0326
COMPRESSED = 0x02
MAX_FRAME = 8 * 1024 * 1024
GUI_SHA256 = "e3624ac1914c9aaf7f8e9f5058b54fdfe49622d434bc4cc49cdfe0a5ef34f046"
DEFAULT_PROFILE = Path(__file__).resolve().with_name("cks_login.json")
DEFAULT_HOSTS = ("192.168.29.11",)
DEFAULT_RULES = DEFAULT_PROFILE.with_name("msg.json")
ERROR_LOG = DEFAULT_PROFILE.with_name("msgprove.log")
DATE_FORMAT = "%Y-%m-%d %H:%M"
ROLE_CHECK_INTERVAL = 5
RECONNECT_DELAY = 3


class CksError(Exception):
    """A connection or application protocol error."""


class CksAuthError(CksError):
    """The node rejected authentication."""


class ConfirmationTimeout(CksError):
    """The node did not report the outcome of an automatic confirmation."""


@dataclass(frozen=True)
class NoticeRule:
    pattern: re.Pattern[str]
    time_range: Optional[tuple[time, time]] = None

    def matches(self, text, clock):
        if self.time_range is not None:
            if clock is None:
                return False
            start, end = self.time_range
            in_range = start <= clock < end if start < end else clock >= start or clock < end
            if not in_range:
                return False
        return self.pattern.search(text) is not None


def load_time_range(bounds, index):
    if not isinstance(bounds, dict) or bounds.keys() != {"from", "to"}:
        raise CksError(f"у правила №{index} поле time должно содержать from и to")
    try:
        if any(
            not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value)
            for value in bounds.values()
        ):
            raise ValueError
        start, end = time.fromisoformat(bounds["from"]), time.fromisoformat(bounds["to"])
    except ValueError:
        raise CksError(f"у правила №{index} границы времени должны быть в формате ЧЧ:ММ") from None
    if start == end:
        raise CksError(f"у правила №{index} начало и конец интервала должны различаться")
    return start, end


def load_rules(path):
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise CksError("не удалось прочитать файл правил") from None
    except (ValueError, RecursionError):
        raise CksError("не удалось разобрать JSON файла правил") from None
    if not isinstance(rules, list):
        raise CksError("в файле правил ожидается массив")

    loaded_rules = []
    for index, rule in enumerate(rules, 1):
        if not isinstance(rule, dict) or not isinstance(rule.get("pattern"), str):
            raise CksError(f"правило №{index} должно содержать строковый шаблон")
        kind, pattern = rule.get("type"), rule["pattern"]
        if kind == "literal":
            pattern = re.escape(pattern)
        elif kind != "regex":
            raise CksError(f"у правила №{index} ожидается тип literal или regex")
        try:
            compiled = re.compile(pattern)
        except (re.error, OverflowError, RecursionError):
            raise CksError(f"у правила №{index} некорректное регулярное выражение") from None
        time_range = load_time_range(rule["time"], index) if "time" in rule else None
        loaded_rules.append(NoticeRule(compiled, time_range))
    return loaded_rules


def log_auto_error(message):
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    line = f"{timestamp} {message}"
    try:
        with ERROR_LOG.open("a", encoding="utf-8") as file:
            file.write(line + "\n")
    except OSError:
        print(f"{line} (не удалось записать в msgprove.log)", file=sys.stderr, flush=True)


def report_auto_status(state):
    try:
        status.write_status(state)
    except OSError:
        log_auto_error("Не удалось обновить статус автоподтверждения")


class AutoConfirm:
    def __init__(self, rules):
        self.rules = rules
        self.attempted = set()
        self.pending = {}

    @property
    def deadline(self):
        first = next(iter(self.pending.values()), None)
        return first[1] if first is not None else None

    def handle(self, connection, command, reply_id, data):
        if command == NEW_NOTICE:
            self.send_if_matched(connection, data)
        elif command == NOTICES_MARKED_READ:
            entries = data.get("entries")
            if isinstance(entries, list):
                confirmed = {identity(entry) for entry in entries if isinstance(entry, dict)}
                for request, (key, _) in list(self.pending.items()):
                    if key in confirmed:
                        del self.pending[request]
        elif command == ERROR and reply_id in self.pending:
            key, _ = self.pending.pop(reply_id)
            log_auto_error(f"ЦКС отклонил подтверждение {':'.join(key)}")

    def send_if_matched(self, connection, notice):
        if notice.get("is_read"):
            return
        key, notice_text = identity(notice), notice.get("text")
        if key is None or key in self.attempted or not isinstance(notice_text, str):
            return
        timestamp = notice.get("dt")
        event_time = None
        if isinstance(timestamp, str) and timestamp[10:11] in ("T", " "):
            event_time = parse_notice_datetime(timestamp)
        clock = event_time.time() if event_time is not None else None
        if not any(rule.matches(notice_text, clock) for rule in self.rules):
            return

        self.attempted.add(key)
        try:
            connection.sock.settimeout(connection.timeout)
            request = connection.send_mark_read(*key)
            self.pending[request] = (key, monotonic() + connection.timeout)
        except (OSError, KeyboardInterrupt):
            self.log_unknown(key)
            raise

    @staticmethod
    def log_unknown(key):
        log_auto_error(f"Результат подтверждения {':'.join(key)} неизвестен")

    def close_session(self):
        for key, _ in self.pending.values():
            self.log_unknown(key)
        self.pending.clear()


@dataclass(frozen=True)
class LoginParameters:
    challenge_suffix: bytes
    password_prefix: bytes
    password_suffix: bytes
    alphabet: dict
    password: Optional[str] = field(default=None, repr=False)
    hosts: tuple[str, ...] = DEFAULT_HOSTS

    @classmethod
    def from_gui(cls, path):
        image = path.read_bytes()
        if hashlib.sha256(image).hexdigest() != GUI_SHA256:
            raise CksError(f"неподдерживаемая версия GUI в {path}")

        def literal(offset):
            return image[offset:image.index(b"\0", offset)]

        latin = literal(0x2A1668).decode("ascii")
        cyrillic = literal(0x2A15FC).decode("utf-8")
        return cls(
            literal(0x2A1C3D),
            literal(0x286CE5),
            literal(0x286CDE),
            str.maketrans(latin, cyrillic),
        )

    def save_profile(self, path, *, update=False):
        body = {
            "version": 2,
            "challenge_suffix": self.challenge_suffix.hex(),
            "password_prefix": self.password_prefix.hex(),
            "password_suffix": self.password_suffix.hex(),
            "alphabet": list(self.alphabet.items()),
            "hosts": self.hosts,
        }
        if self.password is not None:
            body["password"] = self.password
        if update:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as file:
                temporary = Path(file.name)
                try:
                    json.dump(body, file, indent=2)
                    file.close()
                    temporary.replace(path)
                finally:
                    file.close()
                    temporary.unlink(missing_ok=True)
            return
        try:
            with path.open("x", encoding="utf-8") as file:
                json.dump(body, file, indent=2)
        except FileExistsError:
            raise CksError(f"профиль уже существует в {path}") from None

    @classmethod
    def from_profile(cls, path):
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            hosts = DEFAULT_HOSTS
            if isinstance(body, dict):
                if body["version"] != 2:
                    raise ValueError
                challenge, prefix, suffix, alphabet = (
                    body[key] for key in ("challenge_suffix", "password_prefix", "password_suffix", "alphabet")
                )
                password = body.get("password")
                if password is not None and (not isinstance(password, str) or not password):
                    raise ValueError
                if "hosts" in body:
                    configured_hosts = body["hosts"]
                    if not isinstance(configured_hosts, list) or not configured_hosts or any(
                        not isinstance(host, str) or len(host.split()) != 1
                        for host in configured_hosts
                    ):
                        raise CksError("поле hosts в профиле ЦКС должно содержать список адресов узлов")
                    hosts = tuple(dict.fromkeys(host.strip() for host in configured_hosts))
            else:
                version, challenge, prefix, suffix, alphabet = body
                if version != 1:
                    raise ValueError
                password = None
            mapping = dict(alphabet)
            if any(
                not isinstance(code, int) or not 0 <= code <= 0x10FFFF
                for pair in mapping.items() for code in pair
            ):
                raise ValueError
            return cls(bytes.fromhex(challenge), bytes.fromhex(prefix),
                       bytes.fromhex(suffix), mapping, password, hosts)
        except (KeyError, ValueError, TypeError):
            raise CksError("формат локального профиля ЦКС не поддерживается") from None

    def authorization(self, nonce, password, password_required):
        random_hash = nonce.encode("utf-8")
        result = {
            "hash": hashlib.md5(random_hash + self.challenge_suffix).hexdigest(),
        }
        if password_required:
            normalized = password.translate(self.alphabet).upper().encode("utf-8")
            password_hash = hashlib.md5(
                self.password_prefix + normalized + self.password_suffix
            ).hexdigest()
            result["user_password_hash"] = password_hash
            result["password_hash"] = hashlib.md5(
                b"random" + password_hash.encode("ascii") + b"hash" + random_hash
            ).hexdigest()
        return result


class CksConnection:
    def __init__(self, sock, timeout):
        self.sock = sock
        self.timeout = timeout
        self.sequence = 0
        self.buffer = bytearray()
        self.check_stop = None

    def _send(self, command, data=None, request_id=None):
        if self.check_stop is not None:
            self.check_stop()
        if request_id is None:
            self.sequence += 1
            request_id = self.sequence
        payload = b"" if data is None else json.dumps(
            data, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        frame = HEADER.pack(command, request_id, len(payload), 0, 0)
        self.sock.sendall(frame + payload)
        return request_id

    def _fill_buffer(self, count, deadline):
        while len(self.buffer) < count:
            if self.check_stop is not None:
                self.check_stop()
            if deadline is None:
                # Poll so Ctrl+C can interrupt an idle socket on Windows.
                self.sock.settimeout(1)
            else:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("истекло время ожидания ответа ЦКС")
                self.sock.settimeout(min(remaining, 1) if self.check_stop else remaining)
            try:
                part = self.sock.recv(count - len(self.buffer))
            except socket.timeout:
                if deadline is not None and (not self.check_stop or monotonic() >= deadline):
                    raise TimeoutError("истекло время ожидания ответа ЦКС") from None
                continue
            if not part:
                raise CksError("ЦКС закрыл соединение")
            self.buffer.extend(part)

    def _receive(self, deadline):
        while True:
            self._fill_buffer(HEADER.size, deadline)
            command, request_id, json_size, extra_size, flags = HEADER.unpack_from(self.buffer)
            if json_size + extra_size > MAX_FRAME:
                raise CksError("слишком большой пакет от ЦКС")
            size = HEADER.size + json_size + extra_size
            self._fill_buffer(size, deadline)
            payload = bytes(self.buffer[HEADER.size:HEADER.size + json_size])
            del self.buffer[:size]
            if command == PING:
                self._send(PONG, request_id=request_id)
                continue
            if flags & COMPRESSED and payload:
                if len(payload) < 4:
                    raise CksError("повреждён заголовок сжатого пакета ЦКС")
                size = int.from_bytes(payload[:4], "big")
                if size > MAX_FRAME:
                    raise CksError("слишком большой пакет после распаковки")
                stream = zlib.decompressobj()
                payload = stream.decompress(payload[4:], size + 1)
                if len(payload) != size or not stream.eof:
                    raise CksError("не удалось распаковать пакет ЦКС")
            if not payload:
                return command, request_id, {}
            try:
                data = json.loads(payload)
            except (ValueError, RecursionError):
                # Some control frames carry binary data, not a JSON object.
                if command in (AUTH, ERROR, QUERY_RESULT, NEW_NOTICE, NOTICES_MARKED_READ, NODE_STATE):
                    raise CksError(f"некорректный ответ ЦКС (0x{command:04x})") from None
                data = {}
            if not isinstance(data, dict):
                raise CksError(f"неожиданный формат ответа ЦКС (0x{command:04x})")
            return command, request_id, data

    def _error(self, data):
        return CksError(data.get("error") or "ЦКС отклонил запрос")

    def _auth_reply(self, request_id):
        deadline = monotonic() + self.timeout
        while True:
            command, reply_id, data = self._receive(deadline)
            if command == ERROR and reply_id in (0, request_id):
                raise CksAuthError(str(self._error(data)))
            if command == AUTH and reply_id in (0, request_id):
                return data

    def login(self, parameters, read_password):
        request = self._send(AUTH, {
            "pid": os.getpid(),
            "version": 1,
            "ping_enabled": False,
            "ping_interval": 5000,
            "ping_timeout": 15000,
            "use_compression": False,
            "process_name": "gui",
            "machine_name": socket.gethostname(),
        })
        reply = self._auth_reply(request)
        if reply.get("success") is True:
            return
        nonce = reply.get("random_hash")
        if not isinstance(nonce, str) or not nonce:
            raise CksAuthError(str(self._error(reply)))
        required = reply.get("password_required") is True
        password = read_password() if required else ""
        proof = parameters.authorization(nonce, password, required)
        request = self._send(AUTH, proof)
        reply = self._auth_reply(request)
        if reply.get("success") is not True:
            raise CksAuthError(str(self._error(reply)))

    def is_master(self):
        request = self._send(GET_NODE_STATE)
        deadline = monotonic() + self.timeout
        while True:
            command, reply_id, data = self._receive(deadline)
            if command == ERROR and reply_id in (0, request):
                raise self._error(data)
            if command == NODE_STATE and reply_id == request:
                is_master = data.get("is_master")
                if not isinstance(is_master, bool):
                    raise CksError("ЦКС вернул состояние узла без признака основной роли")
                return is_master

    def list_notices(self, start, end, include_read, limit, subscribe=False):
        request = self._send(QUERY, {
            "dt_from": start.strftime(DATE_FORMAT),
            "dt_till": end.strftime(DATE_FORMAT),
            "get_marked_read": include_read,
            "including_user": False,
            "short_view": True,
            "max_count": limit,
            "batch_max_count": min(limit, 200),
            "batch_max_time": 2000,
            "max_packet_size": 1024 * 1024,
            "subscribe": subscribe,
        })
        deadline = monotonic() + self.timeout
        notices = []
        while True:
            command, reply_id, data = self._receive(deadline)
            if command == ERROR and reply_id in (0, request):
                raise self._error(data)
            if command != QUERY_RESULT or reply_id != request:
                continue
            log = data.get("log", [])
            if not isinstance(log, list) or not all(isinstance(item, dict) for item in log):
                raise CksError("ЦКС вернул список извещений неожиданного формата")
            notices.extend(log)
            if data.get("search_finished") is True:
                return notices

    def watch_notices(self, on_notice=None, *, check_role=False, auto_confirm=None):
        request = self._send(QUERY, {
            "subscribe": True,
            "short_view": True,
            "including_user": False,
            "get_marked_read": False,
        })
        next_check = monotonic() + ROLE_CHECK_INTERVAL if check_role else None
        role_request = None
        awaiting_subscription = auto_confirm is not None
        while True:
            confirm_deadline = auto_confirm.deadline if auto_confirm is not None else None
            deadlines = [deadline for deadline in (next_check, confirm_deadline) if deadline is not None]
            deadline = min(deadlines, default=None)
            try:
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError
                command, reply_id, data = self._receive(deadline)
            except TimeoutError:
                if confirm_deadline is not None and deadline == confirm_deadline:
                    raise ConfirmationTimeout from None
                if not check_role or role_request is not None:
                    raise
                self.sock.settimeout(self.timeout)
                role_request = self._send(GET_NODE_STATE)
                next_check = monotonic() + self.timeout
                continue
            if command == ERROR and reply_id in (0, request):
                raise self._error(data)
            if role_request is not None and command == ERROR and reply_id == role_request:
                raise self._error(data)
            if check_role and command == NODE_STATE and reply_id in (0, role_request):
                active = data.get("is_master")
                if not isinstance(active, bool):
                    raise CksError("ЦКС вернул состояние узла без признака основной роли")
                if not active:
                    raise CksError("узел перешёл в резерв")
                if role_request is not None and reply_id == role_request:
                    role_request = None
                    next_check = monotonic() + ROLE_CHECK_INTERVAL
            if auto_confirm is not None:
                if awaiting_subscription and (
                    (command == QUERY_RESULT and reply_id == request) or command == NEW_NOTICE
                ):
                    report_auto_status("running")
                    awaiting_subscription = False
                auto_confirm.handle(self, command, reply_id, data)
            elif command == NEW_NOTICE:
                on_notice(data)

    def send_mark_read(self, file_date, file_pos):
        return self._send(MARK_READ, {
            "entries": [{"file_date": file_date, "file_pos": file_pos}],
        })

    def mark_read(self, file_date, file_pos):
        try:
            request = self.send_mark_read(file_date, file_pos)
        except OSError as exc:
            raise CksError(
                "результат подтверждения неизвестен. Обновите список перед повтором"
            ) from exc
        deadline = monotonic() + self.timeout
        while True:
            try:
                command, reply_id, data = self._receive(deadline)
            except (TimeoutError, CksError, OSError) as exc:
                raise CksError(
                    "результат подтверждения неизвестен. Обновите список перед повтором"
                ) from exc
            if command == ERROR and reply_id in (0, request):
                raise self._error(data)
            if command == NOTICES_MARKED_READ:
                entries = data.get("entries")
                if isinstance(entries, list) and any(
                    isinstance(entry, dict) and identity(entry) == (file_date, file_pos)
                    for entry in entries
                ):
                    return


@contextmanager
def connect_cks(hosts, port, timeout, parameters, read_password, *, check_stop=None):
    select_master = len(hosts) > 1
    skipped = []
    for host in hosts:
        if check_stop is not None:
            check_stop()
        with ExitStack() as candidate:
            try:
                sock = candidate.enter_context(socket.create_connection((host, port), timeout))
                connection = CksConnection(sock, timeout)
                connection.check_stop = check_stop
                connection.login(parameters, read_password)
                if select_master and not connection.is_master():
                    skipped.append(f"{host} (резервный)")
                    continue
            except CksAuthError:
                raise
            except (CksError, OSError, zlib.error) as exc:
                if not select_master:
                    raise
                skipped.append(f"{host} ({exc})")
                continue
            yield host, connection
            return
    raise CksError("основной узел ЦКС не найден. Проверены " + ", ".join(skipped))


def watch_cks(args, parameters, password):
    hosts = args.hosts or parameters.hosts
    check_role = len(hosts) > 1
    while True:
        host = None
        try:
            with connect_cks(hosts, args.port, args.timeout, parameters, lambda: password) as (host, connection):
                connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                print(f"ЦКС {host}. Ожидание новых извещений. Для выхода нажмите Ctrl+C.",
                      file=sys.stderr, flush=True)
                connection.watch_notices(print_notice, check_role=check_role)
        except CksAuthError:
            raise
        except (CksError, OSError, zlib.error) as exc:
            if not check_role:
                raise
            print(f"{exc}. Повторный поиск основного узла.", file=sys.stderr, flush=True)
            if host is not None:
                hosts = tuple(candidate for candidate in hosts if candidate != host) + (host,)
            sleep(RECONNECT_DELAY)


def auto_ack_cks(args, check_stop):
    try:
        auto_confirm = AutoConfirm(load_rules(args.rules))
    except CksError as exc:
        log_auto_error(f"Ошибка запуска: {exc}")
        return 1
    try:
        parameters = LoginParameters.from_profile(args.profile or DEFAULT_PROFILE)
    except CksError as exc:
        log_auto_error(f"Ошибка запуска: {exc}")
        return 1
    except (OSError, RecursionError):
        log_auto_error("Ошибка запуска: не удалось прочитать профиль ЦКС")
        return 1

    def profile_password():
        if parameters.password is None:
            raise CksAuthError("в профиле ЦКС отсутствует пароль оператора")
        return parameters.password

    hosts = args.hosts or parameters.hosts
    check_role = len(hosts) > 1
    while True:
        check_stop()
        host = None
        try:
            with connect_cks(
                hosts, args.port, args.timeout, parameters, profile_password, check_stop=check_stop
            ) as (host, connection):
                connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                connection.sock.settimeout(args.timeout)
                connection.watch_notices(check_role=check_role, auto_confirm=auto_confirm)
        except CksAuthError:
            log_auto_error("Ошибка входа в ЦКС: проверьте профиль и пароль оператора")
            return 1
        except ConfirmationTimeout:
            log_auto_error("Истекло время ожидания ответа ЦКС на подтверждение")
            report_auto_status("blocked")
        except (CksError, OSError, UnicodeError, zlib.error):
            # A server-provided error can contain data that should not be logged.
            log_auto_error("Ошибка подключения к ЦКС" if host is None else "Связь с ЦКС потеряна")
            report_auto_status("blocked")
        finally:
            auto_confirm.close_session()
        if host is not None:
            hosts = tuple(candidate for candidate in hosts if candidate != host) + (host,)
        sleep(RECONNECT_DELAY)


def stop_auto_ack(_signal, _frame):
    raise KeyboardInterrupt


def run_auto_ack(args):
    started_at = time_ns()

    def check_stop():
        try:
            requested_at = status.STOP_FILE.stat().st_mtime_ns
        except FileNotFoundError:
            return
        if requested_at >= started_at:
            raise KeyboardInterrupt

    try:
        with status.exclusive_lock(status.RUN_LOCK):
            previous = signal.signal(signal.SIGTERM, stop_auto_ack)
            try:
                report_auto_status("starting")
                result = auto_ack_cks(args, check_stop)
            except KeyboardInterrupt:
                report_auto_status("stopping")
                return 0
            except Exception:
                report_auto_status("blocked")
                raise
            else:
                report_auto_status("blocked" if result else "stopping")
                return result
            finally:
                signal.signal(signal.SIGTERM, previous)
                status.STOP_FILE.unlink(missing_ok=True)
    except status.LockBusy:
        print("Автоподтверждение уже запущено", file=sys.stderr)
        return 1


def parse_notice_datetime(value):
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def identity(notice):
    file_date, file_pos = notice.get("file_date"), notice.get("file_pos")
    if not isinstance(file_pos, str) or not re.fullmatch(r"[0-9a-fA-F]{1,16}", file_pos):
        return None
    try:
        day = date.fromisoformat(file_date) if isinstance(file_date, str) else None
    except ValueError:
        day = None
    if day is None:
        # Like the CKS GUI, use the event date when the short log omits file_date.
        event_time = parse_notice_datetime(notice.get("dt"))
        if event_time is None:
            return None
        day = event_time.date()
    return day.isoformat(), format(int(file_pos, 16), "x")


def notice_id(value):
    day, separator, position = value.partition(":")
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("ожидается идентификатор ГГГГ-ММ-ДД:позиция") from None
    entry = identity({"file_date": day, "file_pos": position})
    if not separator or entry is None:
        raise argparse.ArgumentTypeError("позиция должна содержать 1–16 шестнадцатеричных цифр")
    return entry


def time_arg(value):
    try:
        return datetime.strptime(value, DATE_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("ожидается дата и время UTC в формате ГГГГ-ММ-ДД ЧЧ:ММ") from None


def print_notice(notice):
    key = identity(notice)
    label = ":".join(key) if key else "недоступен"
    state = "прочитано" if notice.get("is_read") else "новое"
    # Prevent control characters in event text from changing the terminal.
    line = f"ID {label}  {notice.get('dt', '')}  [{state}]  {notice.get('text', '')}"
    print("".join(char if char.isprintable() else " " for char in line), flush=True)


def read_operator_password():
    if not sys.stdin.isatty():
        raise CksError("откройте интерактивный терминал для ввода пароля оператора")
    password = getpass.getpass("Пароль оператора ЦКС: ")
    if not password:
        raise CksError("пароль не введён")
    return password


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Извещения оператора ЦКС «Монитор» 8.4")
    parser.add_argument("--host", action="append", dest="hosts", metavar="АДРЕС",
                        help="адрес узла ЦКС вместо списка hosts из профиля. Можно указать несколько раз")
    parser.add_argument("--port", type=int, default=5088, help="порт cks_commserv (5088)")
    parser.add_argument("--gui-binary", type=Path, help="путь к gui.exe для команды prepare")
    parser.add_argument("--profile", type=Path, help="путь к JSON-профилю (обычно cks_login.json)")
    parser.add_argument("--timeout", type=float, default=12, help="таймаут в секундах")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="показать список извещений")
    listing.add_argument("--all", action="store_true", help="включить обработанные")
    listing.add_argument("--since", type=time_arg, help="начало периода (UTC)")
    listing.add_argument("--until", type=time_arg, help="конец периода (UTC)")
    listing.add_argument("--limit", type=int, default=100, help="максимум записей (100)")
    listing.add_argument("--count-only", action="store_true", help="вывести количество без текста")
    commands.add_parser("watch", help="ожидать новые извещения в одной сессии ЦКС")
    auto_ack = commands.add_parser("auto-ack", help="подтверждать новые извещения по правилам")
    auto_ack.add_argument("--rules", type=Path, default=DEFAULT_RULES, help="путь к файлу правил (msg.json)")
    commands.add_parser("prepare", help="создать JSON-профиль из совместимого gui.exe")
    commands.add_parser("set-password", help="записать пароль оператора в JSON-профиль")
    confirm = commands.add_parser("ack", help="подтвердить одно извещение вручную")
    confirm.add_argument("id", type=notice_id, help="идентификатор из вывода list")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        if args.gui_binary is None:
            parser.error("для prepare укажите путь через --gui-binary")
    elif args.gui_binary is not None:
        parser.error("--gui-binary используется только с prepare")
    args.hosts = tuple(dict.fromkeys(args.hosts or ()))
    if not 1 <= args.port <= 65535 or not 1 <= args.timeout <= 120:
        parser.error("укажите допустимый TCP-порт и таймаут от 1 до 120 секунд")
    if args.command == "list":
        this_minute = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        args.until = args.until or this_minute + timedelta(minutes=1)
        args.since = args.since or args.until - timedelta(days=1)
        if args.since >= args.until or not 1 <= args.limit <= 2000:
            parser.error("проверьте диапазон времени и --limit (1–2000)")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "auto-ack":
            return run_auto_ack(args)
        profile_path = args.profile or DEFAULT_PROFILE
        if args.command == "prepare":
            parameters = LoginParameters.from_gui(args.gui_binary)
            parameters = replace(parameters, hosts=args.hosts or parameters.hosts)
            parameters.save_profile(profile_path)
            print(f"Создан профиль {profile_path}")
            return 0
        if args.command == "set-password":
            parameters = LoginParameters.from_profile(profile_path)
            replace(parameters, password=read_operator_password()).save_profile(profile_path, update=True)
            print(f"Пароль записан в {profile_path}")
            return 0
        if args.command == "ack" and not sys.stdin.isatty():
            raise CksError("для ручного подтверждения нужен интерактивный терминал")
        parameters = LoginParameters.from_profile(profile_path)
        hosts = args.hosts or parameters.hosts
        # Prompt before opening the connection. The CKS challenge has a short lifetime.
        password = parameters.password or read_operator_password()
        if args.command == "watch":
            watch_cks(args, parameters, password)
            return 0
        with connect_cks(hosts, args.port, args.timeout, parameters, lambda: password) as (host, connection):
            del password
            if len(hosts) > 1:
                print(f"Основной узел ЦКС — {host}", file=sys.stderr, flush=True)
            if args.command == "list":
                notices = connection.list_notices(
                    args.since, args.until, args.all, args.limit
                )
                if not args.count_only:
                    for notice in notices:
                        print_notice(notice)
                    if not notices and not args.all:
                        print("Чтобы показать обработанные извещения, добавьте --all.")
                print(f"Получено извещений: {len(notices)}")
                return 0

            file_date, file_pos = args.id
            day = datetime.combine(date.fromisoformat(file_date), datetime.min.time(), timezone.utc)
            notices = connection.list_notices(day, day + timedelta(days=1), False, 2000, True)
            selected = next((notice for notice in notices if identity(notice) == args.id), None)
            if selected is None or selected.get("is_read"):
                raise CksError("извещение не найдено среди необработанных записей этого дня")
            print_notice(selected)
            key = ":".join(args.id)
            typed = input(f"Чтобы подтвердить извещение, введите его идентификатор {key}: ")
            if typed.strip() != key:
                print("Подтверждение отменено.")
                return 1
            if len(hosts) > 1 and not connection.is_master():
                raise CksError("роль узла изменилась. Выполните команду заново для основного узла")
            connection.mark_read(file_date, file_pos)
            print(f"ЦКС подтвердил обработку {key}.")
            return 0
    except (CksError, OSError, zlib.error, EOFError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.command == "auto-ack":
            return 0
        if args.command == "watch":
            print("\nПросмотр завершён.")
            return 0
        print("\nОперация прервана.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
