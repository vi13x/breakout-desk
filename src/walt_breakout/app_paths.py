"""Installed resources, per-user state and an explicit offline legacy migration."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import ExitStack, closing
from dataclasses import dataclass
from importlib import resources
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .secret_store import SecretStore, SecretStoreError, atomic_private_write, dpapi, read_private

_RESOURCES = ExitStack()
_OAUTH_NAMES = ("walt-oauth.json", "walt-oauth-readonly.json", "walt-oauth-trade.json")


def _package_path(relative):
    parts = PurePosixPath(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts) or relative.startswith("/"):
        raise ValueError("Некорректный путь ресурса")
    node = resources.files("walt_breakout").joinpath(*parts)
    # Wheels are installed as normal files. as_file also keeps zip resources alive.
    if isinstance(node, Path):
        path = node
    else:
        path = _RESOURCES.enter_context(resources.as_file(node))
    if not path.exists():
        raise FileNotFoundError("Не найден обязательный ресурс приложения")
    return path.resolve()


def resources_root():
    return _package_path("resources")


def resource_path(relative):
    return _package_path("resources/" + str(relative).replace("\\", "/"))


def ui_path():
    return _package_path("ui")


def data_directory(explicit=None, *, platform=None, environment=None, home=None):
    environment = os.environ if environment is None else environment
    platform = sys.platform if platform is None else platform
    if explicit is not None or environment.get("BREAKOUT_DATA_DIR"):
        raw = explicit if explicit is not None else environment["BREAKOUT_DATA_DIR"]
        if not isinstance(raw, str | Path) or not str(raw).strip():
            raise ValueError("Некорректный каталог данных")
        return Path(raw).expanduser().resolve()
    home = Path.home() if home is None else Path(home)
    if platform == "win32":
        root = Path(environment.get("LOCALAPPDATA") or home / "AppData" / "Local")
        return (root / "BreakoutDesk" / "state").resolve()
    if platform.startswith("linux"):
        root = Path(environment.get("XDG_STATE_HOME") or home / ".local" / "state")
        if not root.is_absolute():
            root = home / ".local" / "state"
        return (root / "breakout-desk").resolve()
    return (home / "Library" / "Application Support" / "BreakoutDesk").resolve()


@dataclass(frozen=True)
class AppPaths:
    project_root: Path
    data_dir: Path
    log_dir: Path
    explicit_project: bool

    @classmethod
    def create(cls, project_root=None, *, data_dir=None):
        explicit = project_root is not None
        project = Path(project_root).resolve() if explicit else resources_root()
        data = (
            (project / "data" / "desktop")
            if explicit and data_dir is None and not os.environ.get("BREAKOUT_DATA_DIR")
            else data_directory(data_dir)
        )
        log = (
            project / "logs" / "desktop"
            if explicit and data_dir is None and not os.environ.get("BREAKOUT_DATA_DIR")
            else data / "logs"
        )
        return cls(project, data, log, explicit)


def _legacy_directory(source):
    source = Path(source).expanduser().resolve()
    if (source / "data" / "desktop").is_dir():
        source = source / "data" / "desktop"
    return source


def _known_entries(folder):
    if not folder.is_dir():
        return []
    return [
        item
        for item in folder.iterdir()
        if item.name not in {".runtime-owner.lock", ".migration.lock"}
    ]


def _read_legacy_file(path, limit=32_000_000):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Некорректный файл прежней установки")
        result = stream.read(limit + 1)
    if len(result) > limit:
        raise ValueError("Слишком большой файл прежней установки")
    return result


def _source_active(folder):
    from .store import ProcessLock

    paths = [folder / ".runtime-owner.lock", folder / "live-actions.lock"]
    paths.extend(folder.rglob("*.sqlite3.lock"))
    for path in paths:
        if not path.is_file():
            continue
        try:
            lock = ProcessLock(path)
            lock.close()
        except RuntimeError:
            return True
    return False


class LegacyMigration:
    """No source credential is read until migrate() is explicitly invoked."""

    def __init__(self, target, *, secret_backend=None):
        self.target = Path(target).resolve()
        self.secret_backend = secret_backend

    def status(self, source=None):
        if source is None:
            return {
                "state": "source_required",
                "can_migrate": False,
                "message": "Выберите каталог прежней установки для явного переноса",
            }
        try:
            folder = _legacy_directory(source)
            overlap = (
                folder == self.target
                or folder in self.target.parents
                or self.target in folder.parents
            )
            populated = bool(_known_entries(self.target))
            active = folder.is_dir() and _source_active(folder)
            ready = folder.is_dir() and not overlap and not populated and not active
            return {
                "state": "source_active"
                if active
                else "ready"
                if ready
                else "target_not_empty"
                if populated
                else "invalid_source",
                "can_migrate": ready,
                "source": str(folder),
                "target": str(self.target),
                "oauth_present": any((folder / name).is_file() for name in _OAUTH_NAMES),
                "message": "Сначала остановите прежнюю установку"
                if active
                else "Перенос требует отдельного действия владельца"
                if ready
                else "Нужны отдельный исходный каталог и пустой новый каталог данных",
            }
        except (OSError, ValueError, TypeError):
            return {
                "state": "invalid_source",
                "can_migrate": False,
                "message": "Не удалось проверить каталоги переноса",
            }

    def _store(self, path):
        return SecretStore(path, backend=self.secret_backend)

    def _oauth(self, path):
        raw = json.loads(read_private(path))
        if not isinstance(raw, dict):
            raise ValueError("Повреждена прежняя авторизация; перенос остановлен")
        if raw.get("version") == 2:
            raw = self._store(path).load()
        elif "dpapi" in raw:
            raw = json.loads(dpapi(base64.b64decode(raw["dpapi"], validate=True), decrypt=True))
        if not isinstance(raw, dict) or not isinstance(raw.get("client"), dict):
            raise ValueError("Не найден исходный OAuth client; новая регистрация запрещена")
        client = raw["client"]
        if not isinstance(client.get("client_id"), str) or not client["client_id"]:
            raise ValueError("Не найден исходный OAuth client; новая регистрация запрещена")
        issuer = str(client.get("issuer", "")).rstrip("/")
        if issuer and issuer != "https://walletbot.me/bot-relay/public-api":
            raise ValueError("Прежний OAuth client относится к другому серверу")
        return {
            key: raw[key]
            for key in ("client", "tokens", "expires_at", "auth_generation")
            if key in raw
        }

    def _convert_settings(self, path, raw_bytes=None):
        raw = json.loads(_read_legacy_file(path) if raw_bytes is None else raw_bytes)
        if not isinstance(raw, dict):
            raise ValueError("Повреждены прежние настройки")
        if path.name == "settings.json":
            token = raw.pop("token", "")
            if raw.get("token_dpapi"):
                token = dpapi(
                    base64.b64decode(raw.pop("token_dpapi"), validate=True), decrypt=True
                ).decode()
            if token:
                if not self._store(path.parent / "telegram-secrets.json").save({"token": token}):
                    raise ValueError("Для переноса нужен защищённый ключ нового хранилища")
                raw["token_secret_ref"] = "telegram-secrets.json"
                raw["remember_token"] = True
        elif path.name == "wallet-settings.json" and raw.get("credentials_dpapi"):
            credentials = json.loads(
                dpapi(base64.b64decode(raw.pop("credentials_dpapi"), validate=True), decrypt=True)
            )
            if not self._store(path.parent / "wallet-secrets.json").save(credentials):
                raise ValueError("Для переноса нужен защищённый ключ нового хранилища")
            raw["credentials_ref"] = "wallet-secrets.json"
        atomic_private_write(path, json.dumps(raw, ensure_ascii=False).encode())

    def _remove_created(self, path):
        if not path.resolve().is_relative_to(self.target):
            raise RuntimeError("Некорректный каталог отката переноса")
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def migrate(self, source, *, owner_lock=None):
        from .store import ProcessLock

        check = self.status(source)
        if not check["can_migrate"]:
            raise ValueError(check["message"])
        folder = Path(check["source"])
        self.target.mkdir(parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700)
        if os.name != "nt":
            if self.target.stat().st_uid != os.getuid():
                raise ValueError("Каталог назначения должен принадлежать владельцу")
            self.target.chmod(0o700)
        stage = self.target.parent / (".breakout-migration-" + uuid4().hex)
        stage.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        oauth_identity = None
        try:
            with ExitStack() as locks:
                for directory in (folder, self.target):
                    lock_path = directory / ".runtime-owner.lock"
                    held = getattr(owner_lock, "handle", None)
                    held_path = Path(held.name).resolve() if held and not held.closed else None
                    if directory == self.target and held_path == lock_path.resolve():
                        continue
                    lock = ProcessLock(lock_path)
                    locks.callback(lock.close)
                for path in sorted(folder.rglob("*")):
                    if path.is_symlink():
                        raise ValueError("Перенос каталогов с символическими ссылками запрещён")
                    if path.is_file() and (
                        path.suffix == ".sqlite3" or path.name == "live-actions.lock"
                    ):
                        lock_path = (
                            path if path.name == "live-actions.lock" else Path(str(path) + ".lock")
                        )
                        lock = ProcessLock(lock_path)
                        locks.callback(lock.close)
                if _known_entries(self.target):
                    raise ValueError("Новый каталог данных уже используется; слияние запрещено")
                oauth_paths = [folder / name for name in _OAUTH_NAMES if (folder / name).is_file()]
                oauth = None
                if oauth_paths:
                    canonical = next(
                        (path for path in oauth_paths if path.name == _OAUTH_NAMES[0]), None
                    )
                    selected = [canonical] if canonical else oauth_paths
                    decoded = [self._oauth(path) for path in selected]
                    identities = {row["client"]["client_id"] for row in decoded}
                    if len(identities) != 1:
                        raise ValueError(
                            "Найдены разные OAuth clients; выберите исходную авторизацию отдельно"
                        )
                    oauth = decoded[0]
                    oauth_identity = hashlib.sha256(
                        oauth["client"]["client_id"].encode()
                    ).hexdigest()
                    if not self._store(stage / "walt-oauth.json").save(oauth):
                        raise ValueError(
                            "Для переноса авторизации нужен защищённый ключ нового хранилища"
                        )
                count = 0
                for path in sorted(folder.rglob("*")):
                    if (
                        not path.is_file()
                        or path.name in _OAUTH_NAMES
                        or path.name.endswith((".lock", "-wal", "-shm", ".tmp"))
                    ):
                        continue
                    if path.name in {"STOP", "ENTRY_PAUSE", "AUTO_ENTRY_PAUSE", "runtime.json"}:
                        continue
                    if path.suffix not in {".json", ".sqlite3", ".jsonl"}:
                        continue
                    destination = stage / path.relative_to(folder)
                    destination.parent.mkdir(
                        parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700
                    )
                    if path.suffix == ".sqlite3":
                        with closing(
                            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                        ) as incoming:
                            with closing(sqlite3.connect(destination)) as outgoing:
                                incoming.backup(outgoing)
                        if os.name != "nt":
                            destination.chmod(0o600)
                    elif path.name in {"settings.json", "wallet-settings.json"}:
                        self._convert_settings(destination, _read_legacy_file(path))
                    else:
                        content = _read_legacy_file(path)
                        envelope = json.loads(content) if path.suffix == ".json" else None
                        if (
                            isinstance(envelope, dict)
                            and envelope.get("version") == 2
                            and "ciphertext" in envelope
                            and "backend" in envelope
                        ):
                            secret = self._store(path).load()
                            if not self._store(destination).save(secret):
                                raise ValueError("Для переноса нужен защищённый ключ хранилища")
                        else:
                            atomic_private_write(destination, content, limit=32_000_000)
                    count += 1
                manifest = {
                    "version": 1,
                    "files": count,
                    "oauth_client_fingerprint": oauth_identity,
                    "source": str(folder),
                    "automatic_resume": False,
                }
                atomic_private_write(stage / "migration.json", json.dumps(manifest).encode())
                rollback = locks.enter_context(ExitStack())
                for path in stage.iterdir():
                    destination = self.target / path.name
                    if destination.exists():
                        raise ValueError("Файл назначения уже существует; перенос отменён")
                    rollback.callback(self._remove_created, destination)
                    path.replace(destination)
                rollback.pop_all()
                return {
                    "ok": True,
                    "files": count,
                    "oauth_preserved": bool(oauth),
                    "target": str(self.target),
                    "message": "Данные перенесены; автоматическая торговля не запускалась",
                }
        finally:
            if stage.resolve().parent == self.target.parent and stage.name.startswith(
                ".breakout-migration-"
            ):
                shutil.rmtree(stage, ignore_errors=True)


def migration_main(argv=None):
    parser = argparse.ArgumentParser(
        description="Explicit offline migration to an empty user-data directory"
    )
    parser.add_argument("--source", required=True)
    parser.add_argument("--data-dir")
    arguments = parser.parse_args(argv)
    migration = LegacyMigration(data_directory(arguments.data_dir))
    try:
        result = migration.migrate(arguments.source)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, SecretStoreError):
        print(
            "Перенос не выполнен. Остановите прежнюю установку, "
            "проверьте защищённое хранилище и пустой каталог назначения.",
            file=sys.stderr,
        )
        return 1
