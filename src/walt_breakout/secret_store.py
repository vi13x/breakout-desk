"""Opaque local secret envelopes; unsupported systems remain session-only."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

MAX_SECRET_BYTES = 512_000


class SecretStoreError(RuntimeError):
    pass


def dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise SecretStoreError("Windows DPAPI недоступен")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_byte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        function = crypt.CryptUnprotectData
        function.argtypes = [
            ctypes.POINTER(Blob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(Blob),
        ]
        ok = function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        function = crypt.CryptProtectData
        function.argtypes = [
            ctypes.POINTER(Blob),
            ctypes.c_wchar_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(Blob),
        ]
        ok = function(
            ctypes.byref(source), "Breakout Desk", None, None, None, 1, ctypes.byref(output)
        )
    if not ok:
        raise SecretStoreError("Защищённое хранилище недоступно этому пользователю")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


def _private_parent(path: Path):
    path.mkdir(parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700)
    if path.is_symlink():
        raise SecretStoreError("Символьная ссылка не подходит для хранилища")
    if os.name != "nt":
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise SecretStoreError("Каталог хранилища должен принадлежать владельцу")


def atomic_private_write(path: Path, data: bytes, *, limit=MAX_SECRET_BYTES * 2):
    if len(data) > limit:
        raise SecretStoreError("Слишком большой защищённый объект")
    _private_parent(path.parent)
    if path.is_symlink():
        raise SecretStoreError("Символьная ссылка не подходит для хранилища")
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o666 if os.name == "nt" else 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        if os.name != "nt":
            path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


def read_private(path: Path, *, limit=MAX_SECRET_BYTES * 2) -> bytes:
    if path.is_symlink():
        raise SecretStoreError("Символьная ссылка не подходит для хранилища")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise SecretStoreError("Некорректный защищённый файл")
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise SecretStoreError("Файл хранилища доступен другим пользователям")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise SecretStoreError("Слишком большой защищённый файл")
    return data


class SessionBackend:
    name = "session"
    available = False

    def encrypt(self, data, associated):
        raise SecretStoreError("Доступно только хранение в памяти текущего сеанса")

    def decrypt(self, data, associated):
        raise SecretStoreError("Защищённый ключ этого компьютера недоступен")


class DpapiBackend:
    name = "dpapi"
    available = True

    def __init__(self, crypt=dpapi):
        self.crypt = crypt

    def encrypt(self, data, associated):
        return self.crypt(associated + b"\x00" + data)

    def decrypt(self, data, associated):
        clear = self.crypt(data, decrypt=True)
        prefix = associated + b"\x00"
        if not clear.startswith(prefix):
            raise SecretStoreError("Защищённый объект относится к другому хранилищу")
        return clear[len(prefix) :]


class CredentialKeyBackend:
    """AES-GCM with a key delivered by systemd LoadCredentialEncrypted."""

    name = "systemd-credential-key"
    available = True

    def __init__(self, key: bytes):
        if not isinstance(key, bytes) or len(key) != 32:
            raise SecretStoreError("Некорректный ключ системной учётной записи")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self._aes = AESGCM(key)

    @classmethod
    def from_environment(cls, environment):
        directory = environment.get("CREDENTIALS_DIRECTORY", "")
        filename = environment.get("BREAKOUT_CREDENTIALS_KEY_FILE", "")
        if not directory or not filename:
            return None
        folder, path = Path(directory), Path(filename)
        if not folder.is_absolute() or not path.is_absolute() or folder.is_symlink():
            raise SecretStoreError("Некорректный каталог системных credentials")
        if path.resolve().parent != folder.resolve() or path.name != "breakout-key":
            raise SecretStoreError("Ключ должен быть предоставлен systemd credentials")
        return cls(read_private(path, limit=32))

    def encrypt(self, data, associated):
        nonce = secrets.token_bytes(12)
        return nonce + self._aes.encrypt(nonce, data, associated)

    def decrypt(self, data, associated):
        if len(data) < 29:
            raise SecretStoreError("Повреждён защищённый объект")
        try:
            return self._aes.decrypt(data[:12], data[12:], associated)
        except Exception:
            raise SecretStoreError("Ключ не подходит или защищённый файл повреждён") from None


class SystemdUserBackend:
    """Modern systemd user-scoped credentials, explicitly host-key bound."""

    name = "systemd-user"
    available = True

    def __init__(self, executable, runner=subprocess.run):
        self.executable, self.runner = str(executable), runner
        result = runner([self.executable, "--version"], capture_output=True, timeout=5, check=False)
        match = re.match(rb"systemd\s+(\d+)", result.stdout)
        if result.returncode or not match or int(match[1]) < 257:
            raise SecretStoreError("Нужен systemd 257+ или системный credential-key")

    def _run(self, operation, data, associated):
        import hashlib

        name = "breakout-" + hashlib.sha256(associated).hexdigest()[:24]
        arguments = [self.executable, "--user", "--no-ask-password", "--name=" + name]
        if operation == "encrypt":
            arguments.append("--with-key=host")
        arguments.extend([operation, "-", "-"])
        result = self.runner(arguments, input=data, capture_output=True, timeout=10, check=False)
        if result.returncode or not result.stdout or len(result.stdout) > MAX_SECRET_BYTES * 2:
            raise SecretStoreError("systemd не разрешил защищённое сохранение credentials")
        return result.stdout

    def encrypt(self, data, associated):
        encrypted = self._run("encrypt", data, associated)
        if self._run("decrypt", encrypted, associated) != data:
            raise SecretStoreError("Проверка защищённого хранилища не пройдена")
        return encrypted

    def decrypt(self, data, associated):
        return self._run("decrypt", data, associated)


def default_backend(*, platform=None, environment=None, runner=subprocess.run):
    platform = sys.platform if platform is None else platform
    environment = os.environ if environment is None else environment
    if platform == "win32":
        return DpapiBackend()
    if platform.startswith("linux"):
        try:
            backend = CredentialKeyBackend.from_environment(environment)
            if backend is not None:
                return backend
            executable = shutil.which("systemd-creds")
            if executable:
                return SystemdUserBackend(executable, runner)
        except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError):
            pass
    return SessionBackend()


class SecretStore:
    """One authenticated JSON object. No secret value appears in status or errors."""

    def __init__(self, path, *, backend=None):
        self.path = Path(path)
        self.backend = default_backend() if backend is None else backend
        self._memory = None
        self._lock = threading.RLock()
        self._error = ""

    def status(self):
        persistent = bool(self.backend.available and not self._error)
        return {
            "backend": self.backend.name,
            "persistent_available": persistent,
            "session_only": not persistent,
            "auto_resume_available": persistent,
            "state": "error" if self._error else "ready" if persistent else "session_only",
            "message": self._error
            or (
                "Защищённое сохранение доступно"
                if persistent
                else "Только текущий сеанс; автоматическое восстановление недоступно"
            ),
        }

    def _associated(self):
        return b"BreakoutDesk.secret.v2:" + self.path.name.encode("utf-8")

    def load(self):
        with self._lock:
            if self._memory is not None:
                return json.loads(json.dumps(self._memory))
            if not self.path.exists():
                return None
            try:
                envelope = json.loads(read_private(self.path))
                if not isinstance(envelope, dict) or envelope.get("version") != 2:
                    raise SecretStoreError("Старое хранилище требует явного переноса владельцем")
                if envelope.get("backend") != self.backend.name or not self.backend.available:
                    raise SecretStoreError(
                        "Нужен защищённый ключ исходного пользователя и компьютера"
                    )
                encrypted = base64.b64decode(envelope["ciphertext"], validate=True)
                clear = self.backend.decrypt(encrypted, self._associated())
                if len(clear) > MAX_SECRET_BYTES:
                    raise SecretStoreError("Слишком большой защищённый объект")
                result = json.loads(clear)
                if not isinstance(result, dict):
                    raise SecretStoreError("Некорректный защищённый объект")
                self._memory = result
                return json.loads(json.dumps(result))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                self._error = "Хранилище повреждено, перенесено или требует явной миграции"
                raise SecretStoreError(self._error) from None

    def save(self, values):
        with self._lock:
            if self._error:
                raise SecretStoreError(self._error)
            try:
                clear = json.dumps(values, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError):
                raise SecretStoreError("Некорректные данные защищённого объекта") from None
            if not isinstance(values, dict) or len(clear) > MAX_SECRET_BYTES:
                raise SecretStoreError("Некорректный размер защищённого объекта")
            if not self.backend.available:
                self._memory = json.loads(clear)
                return False
            try:
                encrypted = self.backend.encrypt(clear, self._associated())
                envelope = json.dumps(
                    {
                        "version": 2,
                        "backend": self.backend.name,
                        "ciphertext": base64.b64encode(encrypted).decode("ascii"),
                    }
                ).encode("ascii")
                atomic_private_write(self.path, envelope)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self._error = (
                    "Защищённое сохранение недоступно; автоматическое восстановление запрещено"
                )
                raise SecretStoreError(self._error) from None
            self._memory = json.loads(clear)
            return True

    def delete(self):
        with self._lock:
            self._memory = None
            if self.path.is_symlink():
                raise SecretStoreError("Символьная ссылка не подходит для хранилища")
            self.path.unlink(missing_ok=True)
            self._error = ""

    def clear_session(self):
        with self._lock:
            self._memory = None
