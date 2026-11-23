"""Native API sessions and explicit, revocable controller pairing."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


class AccessDenied(ValueError):
    pass


def safe_origin(value, *, allow_http_loopback=False):
    if not isinstance(value, str) or len(value) > 512 or any(ord(c) <= 32 for c in value):
        raise ValueError("Укажите адрес сервера HTTPS")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("Некорректный порт сервера") from None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or "\\" in value
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("Нужен адрес сервера без пути, пароля и параметров")
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme != "https" and not (
        allow_http_loopback and loopback and parsed.scheme == "http"
    ):
        raise ValueError("Удалённое управление требует HTTPS")
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class SessionGate:
    """Opaque HttpOnly sessions; CSRF and one-use request IDs are independent."""

    def __init__(self, *, clock=time.monotonic, lifetime=12 * 3600):
        self.clock, self.lifetime = clock, lifetime
        self._lock = threading.RLock()
        self._sessions, self._boot = {}, {}

    def bootstrap_token(self):
        with self._lock:
            self._prune()
            token = secrets.token_urlsafe(32)
            self._boot[digest(token)] = self.clock() + 60
            return token

    def _prune(self):
        now = self.clock()
        self._boot = {key: end for key, end in self._boot.items() if end > now}
        self._sessions = {key: row for key, row in self._sessions.items() if row["expires"] > now}

    def redeem(self, token):
        if not isinstance(token, str) or len(token) > 128:
            raise AccessDenied("Ссылка запуска недействительна")
        with self._lock:
            self._prune()
            expiration = self._boot.pop(digest(token), None)
            if expiration is None or expiration <= self.clock() or len(self._sessions) >= 16:
                raise AccessDenied("Ссылка запуска истекла или уже использована")
            value, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self._sessions[digest(value)] = {
                "csrf": csrf,
                "expires": self.clock() + self.lifetime,
                "requests": {},
                "rate": deque(),
            }
            return value

    def check(self, token, *, csrf=None, request_id=None, mutate=False):
        if not isinstance(token, str) or len(token) > 128:
            raise AccessDenied("Нужен новый запуск приложения")
        with self._lock:
            self._prune()
            row = self._sessions.get(digest(token))
            if row is None:
                raise AccessDenied("Сеанс приложения истёк")
            now = self.clock()
            while row["rate"] and row["rate"][0] < now - 1:
                row["rate"].popleft()
            if len(row["rate"]) >= 120:
                raise AccessDenied("Слишком много запросов")
            row["rate"].append(now)
            if mutate:
                if not isinstance(csrf, str) or not hmac.compare_digest(csrf, row["csrf"]):
                    raise AccessDenied("Проверка сеанса не пройдена")
                if not isinstance(request_id, str) or not re.fullmatch(
                    r"[A-Za-z0-9_-]{16,80}", request_id
                ):
                    raise AccessDenied("Некорректный идентификатор запроса")
                row["requests"] = {key: end for key, end in row["requests"].items() if end > now}
                if request_id in row["requests"] or len(row["requests"]) >= 4096:
                    raise AccessDenied("Повтор запроса отклонён")
                row["requests"][request_id] = now + self.lifetime
            return row["csrf"]

    def close(self):
        with self._lock:
            self._sessions.clear()
            self._boot.clear()


class PairedControllers:
    """The executor persists token hashes only. Pair codes expire and are single-use."""

    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = Path(path), clock
        self._lock = threading.RLock()
        self._codes, self._replays, self._attempts = {}, {}, {}
        self._devices = self._load()

    def _load(self):
        if not self.path.exists():
            return {}
        if self.path.stat().st_size > 131072:
            raise ValueError("Хранилище устройств повреждено")
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or raw.get("version") != 1
            or not isinstance(raw.get("devices"), dict)
        ):
            raise ValueError("Хранилище устройств повреждено")
        devices = raw["devices"]
        if len(devices) > 16:
            raise ValueError("Слишком много подключённых устройств")
        for ident, row in devices.items():
            if (
                not re.fullmatch(r"[a-f0-9]{32}", ident)
                or not isinstance(row, dict)
                or not re.fullmatch(r"[a-f0-9]{64}", str(row.get("token_hash", "")))
                or type(row.get("expires")) not in (int, float)
                or not isinstance(row.get("label"), str)
                or len(row["label"]) > 60
            ):
                raise ValueError("Хранилище устройств повреждено")
        return devices

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + "." + uuid4().hex + ".tmp")
        try:
            with tmp.open("x", encoding="utf-8") as handle:
                if os.name != "nt":
                    tmp.chmod(0o600)
                json.dump({"version": 1, "devices": self._devices}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(self.path)
            if os.name != "nt":
                self.path.chmod(0o600)
        finally:
            tmp.unlink(missing_ok=True)

    def create_code(self):
        with self._lock:
            self._codes.clear()
            code = secrets.token_urlsafe(32)
            self._codes[digest(code)] = self.clock() + 300
            return {"code": code, "expires_ms": int((self.clock() + 300) * 1000)}

    def pair(self, code, label, *, remote_address="unknown"):
        if not isinstance(code, str) or len(code) > 128:
            raise AccessDenied("Недействительный код сопряжения")
        if (
            not isinstance(label, str)
            or not label.strip()
            or len(label) > 60
            or any(ord(c) < 32 for c in label)
        ):
            raise ValueError("Укажите название устройства")
        with self._lock:
            now = self.clock()
            self._attempts = {key: row for key, row in self._attempts.items() if row[0] > now - 60}
            if len(self._attempts) >= 1024 and remote_address not in self._attempts:
                raise AccessDenied("Сопряжение временно недоступно")
            start, count = self._attempts.get(remote_address, (now, 0))
            self._attempts[remote_address] = (start, count + 1)
            if count >= 5:
                raise AccessDenied("Слишком много попыток сопряжения")
            end = self._codes.pop(digest(code), None)
            if end is None or end <= now:
                raise AccessDenied("Код истёк или уже использован")
            if len(self._devices) >= 16:
                raise ValueError("Сначала удалите одно из подключённых устройств")
            token, ident = secrets.token_urlsafe(32), uuid4().hex
            row = {
                "label": label.strip(),
                "token_hash": digest(token),
                "created": now,
                "expires": now + 30 * 86400,
                "role": "controller",
            }
            self._devices[ident] = row
            try:
                self._save()
            except BaseException:
                self._devices.pop(ident)
                raise
            return {
                "device_id": ident,
                "access_token": token,
                "expires_ms": int(row["expires"] * 1000),
                "role": "controller",
            }

    def authorize(self, token, *, request_id=None):
        if not isinstance(token, str) or len(token) > 128:
            raise AccessDenied("Устройство не авторизовано")
        hashed = digest(token)
        with self._lock:
            found = next(
                (
                    ident
                    for ident, row in self._devices.items()
                    if hmac.compare_digest(hashed, row["token_hash"])
                    and row["expires"] > self.clock()
                ),
                None,
            )
            if found is None:
                raise AccessDenied("Доступ устройства истёк или отозван")
            if request_id is not None:
                if not isinstance(request_id, str) or not re.fullmatch(
                    r"[A-Za-z0-9_-]{16,80}", request_id
                ):
                    raise AccessDenied("Некорректный идентификатор запроса")
                now = self.clock()
                self._replays = {key: end for key, end in self._replays.items() if end > now}
                key = found + ":" + request_id
                if key in self._replays or len(self._replays) >= 8192:
                    raise AccessDenied("Повтор запроса отклонён")
                self._replays[key] = now + 30 * 86400
            return found

    def list(self):
        with self._lock:
            return [
                {
                    "id": ident,
                    **{
                        key: copy.deepcopy(value)
                        for key, value in row.items()
                        if key != "token_hash"
                    },
                }
                for ident, row in self._devices.items()
            ]

    def revoke(self, ident):
        with self._lock:
            if ident not in self._devices:
                raise ValueError("Устройство не найдено")
            old = self._devices.pop(ident)
            try:
                self._save()
            except BaseException:
                self._devices[ident] = old
                raise
            return {"revoked": ident}
