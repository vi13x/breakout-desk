"""Local configuration placeholder; no wallet HTTP client or live routing exists."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .desktop_core import _dpapi
from .secret_store import SecretStore, atomic_private_write, default_backend

PROVIDERS = {"walt", "telegram_wallet"}
FIELDS = {"provider", "base_url", "docs_url", "api_key", "api_secret", "remember_secrets"}
BLOCKER = (
    "Учебная конфигурация. Торговый API и полномочия не проверены. "
    "Подключение к кошельку и реальные операции отключены."
)


def secure_storage_supported() -> bool:
    return bool(default_backend().available)


def _use_dpapi() -> bool:
    """Is the Windows DPAPI branch active (as opposed to a portable secret store)?"""
    return os.name == "nt"


def _credential(value) -> str:
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 32 for c in value):
        raise ValueError("Ключ должен быть строкой без управляющих символов")
    return value.strip()


def _public_url(value, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 or c == "\\" for c in value)
    ):
        raise ValueError(f"Проверьте {label}: нужен публичный HTTPS-адрес")
    value = value.strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError
        normalized = host.rstrip(".").lower().encode("idna").decode("ascii")
        try:
            address = ipaddress.ip_address(normalized)
        except ValueError:
            if (
                "." not in normalized
                or normalized.endswith((".localhost", ".local", ".internal", ".test", ".invalid"))
                or any(
                    not part or not all(c.isalnum() or c == "-" for c in part)
                    for part in normalized.split(".")
                )
            ):
                raise ValueError from None
        else:
            if not address.is_global:
                raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError(
            f"Проверьте {label}: нужен публичный HTTPS-адрес без ключей и параметров"
        ) from None
    return value.rstrip("/")


class WalletSettingsStore:
    """Thread-safe local settings. Credentials are never included in public returns.

    Blank credential fields preserve existing values. Without Windows DPAPI the
    credentials live only in this object, even when remember_secrets was requested.
    URL validation is syntactic only and makes no DNS or HTTP requests.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._secret_store = SecretStore(self.path.with_name("wallet-secrets.json"))
        self._lock = threading.RLock()
        self._settings = {"provider": "walt", "base_url": "", "docs_url": ""}
        self._credentials = {"api_key": "", "api_secret": ""}
        self._persisted = False
        self._load()

    def _values(self, incoming: dict) -> tuple[dict, dict, bool]:
        if not isinstance(incoming, dict) or incoming.keys() - FIELDS:
            raise ValueError("Некорректные настройки интеграции кошелька")
        provider = incoming.get("provider", self._settings["provider"])
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise ValueError("Выберите Walt или Telegram Wallet")
        remember = incoming.get("remember_secrets", self._persisted)
        if type(remember) is not bool:
            raise ValueError("Опция сохранения ключей должна быть логической")
        settings = {
            "provider": provider,
            "base_url": _public_url(
                incoming.get("base_url", self._settings["base_url"]), "URL API"
            ),
            "docs_url": _public_url(
                incoming.get("docs_url", self._settings["docs_url"]), "ссылку на документацию"
            ),
        }
        credentials = dict(self._credentials)
        if provider != self._settings["provider"]:
            # Never silently reuse credentials across two different providers.
            credentials = {"api_key": "", "api_secret": ""}
        for key in credentials:
            value = _credential(incoming.get(key, ""))
            if value:
                credentials[key] = value
        if any(
            secret and secret in url
            for secret in credentials.values()
            for url in (settings["base_url"], settings["docs_url"])
        ):
            raise ValueError("Не вставляйте ключи доступа в URL")
        return settings, credentials, remember

    def _snapshot(self, settings: dict, credentials: dict, persisted: bool) -> dict:
        present = any(credentials.values())
        return {
            **settings,
            "api_key_saved": bool(credentials["api_key"]),
            "api_secret_saved": bool(credentials["api_secret"]),
            "remember_secrets": persisted,
            "secret_storage_supported": secure_storage_supported(),
            "secret_storage": ("dpapi" if _use_dpapi() else self._secret_store.backend.name)
            if persisted
            else "session"
            if present
            else "none",
            "configured": bool(settings["base_url"] and credentials["api_key"]),
            "api_verified": False,
            "execution_enabled": False,
            "mode": "paper",
            "state": "integration_blocked",
            "message": BLOCKER,
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot(self._settings, self._credentials, self._persisted)

    def validate_settings(self, values: dict) -> dict:
        """Validate local syntax without saving, authenticating or contacting any host."""
        with self._lock:
            settings, credentials, _ = self._values(values)
            return {
                **self._snapshot(settings, credentials, False),
                "local_validated": True,
                "message": "Формат настроек корректен. Сеть, ключи и торговый API не проверялись.",
            }

    def save_settings(self, values: dict) -> dict:
        with self._lock:
            settings, credentials, remember = self._values(values)
            persisted = remember and secure_storage_supported() and any(credentials.values())
            raw = {"version": 1, **settings, "remember_secrets": bool(persisted)}
            if persisted and _use_dpapi():
                try:
                    encrypted = _dpapi(json.dumps(credentials).encode("utf-8"))
                except Exception:
                    raise RuntimeError("Защищённое сохранение ключей недоступно") from None
                raw["credentials_dpapi"] = base64.b64encode(encrypted).decode("ascii")
            elif persisted:
                if not self._secret_store.save(credentials):
                    raise RuntimeError("Защищённое сохранение ключей недоступно")
                raw["credentials_ref"] = "wallet-secrets.json"
            elif self._secret_store.path.exists():
                self._secret_store.delete()
            atomic_private_write(self.path, json.dumps(raw, ensure_ascii=False, indent=2).encode())
            self._settings, self._credentials, self._persisted = (
                settings,
                credentials,
                bool(persisted),
            )
            return self.snapshot()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            values = {key: raw[key] for key in ("provider", "base_url", "docs_url") if key in raw}
            settings, credentials, _ = self._values(values)
            persisted = False
            if raw.get("remember_secrets") is True and secure_storage_supported():
                try:
                    if raw.get("credentials_ref") == "wallet-secrets.json":
                        decrypted = self._secret_store.load()
                    elif _use_dpapi():
                        encrypted = base64.b64decode(
                            raw.get("credentials_dpapi", ""), validate=True
                        )
                        decrypted = json.loads(_dpapi(encrypted, decrypt=True).decode("utf-8"))
                    else:
                        raise ValueError("Старое хранилище требует миграции")
                    if not isinstance(decrypted, dict) or set(decrypted) != set(credentials):
                        raise ValueError
                    credentials = {key: _credential(decrypted[key]) for key in credentials}
                    if any(
                        secret and secret in url
                        for secret in credentials.values()
                        for url in (settings["base_url"], settings["docs_url"])
                    ):
                        raise ValueError
                    persisted = any(credentials.values())
                except Exception:
                    credentials = {"api_key": "", "api_secret": ""}
            self._settings, self._credentials, self._persisted = (
                settings,
                credentials,
                bool(persisted),
            )
        except (OSError, ValueError, TypeError):
            return  # Corrupt or moved credentials never become a connection.

    def clear_session(self) -> None:
        """Discard in-memory credentials on application shutdown; do not delete files."""
        with self._lock:
            self._credentials = {"api_key": "", "api_secret": ""}
            self._persisted = False


class WalletIntegrationBlocked(NotImplementedError):
    pass


class WalletTradingAdapter:
    """Internal future interface, not the names or schema of any remote API."""

    def prepare_order(self, *args, **kwargs):
        raise WalletIntegrationBlocked(BLOCKER)

    def execute_order(self, *args, **kwargs):
        raise WalletIntegrationBlocked(BLOCKER)
