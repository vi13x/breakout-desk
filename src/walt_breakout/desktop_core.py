"""Thread-safe market scanner and paper accounts used by the desktop terminal."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .app_paths import AppPaths, LegacyMigration, resources_root
from .approval_demo import run_approval_demo
from .config import load_config
from .engine import Engine
from .feed import now_ms
from .http import post_json
from .logging_setup import JsonFormatter
from .models import Position, Quote, Signal, jsonable
from .runtime import run_bot
from .secret_store import SecretStore, dpapi
from .store import read_status
from .strategy_preferences import StrategyParameterStore
from .trading_settings import TradingSettingsStore

PROFILE_FILES = {
    "guarded": "paper.toml",
    "isolated": "paper-isolated.toml",
    "catalog": "paper-catalog.toml",
    "pro": "paper-pro.toml",
}

MANUAL_DISPATCH_TIMEOUT_SECONDS = 5.0


def project_directory() -> Path:
    return resources_root()


def _dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    return dpapi(data, decrypt=decrypt)


def valid_token(token: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{5,}:[A-Za-z0-9_-]{20,160}", token))


def valid_chat_id(chat_id: str) -> bool:
    return bool(re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]{5,32}", chat_id))


class DesktopController:
    def __init__(self, project_root: str | Path | None = None, *, data_dir=None):
        self._paths = AppPaths.create(project_root, data_dir=data_dir)
        self.project_root = self._paths.project_root
        self.data_dir = self._paths.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700)
        self.settings_path = self.data_dir / "settings.json"
        self._token_store = SecretStore(self.data_dir / "telegram-secrets.json")
        self._session_token = ""
        self.trading_preferences = TradingSettingsStore(self.data_dir / "trading-preferences.json")
        self.strategy_preferences = StrategyParameterStore(
            self.data_dir / "strategy-parameters.sqlite3"
        )
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._tg_thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._engine: Engine | None = None
        self._stop_requested = False
        self._events: deque[dict] = deque(maxlen=1000)
        self._event_number = 0
        self._secrets: set[str] = set()
        self._listeners = []
        self._snapshot = {
            "running": False,
            "status": "Остановлен",
            "profile": "guarded",
            "account": {"cash": "5", "equity": "5", "positions": {}},
            "health": {},
            "prices": {},
            "demo": None,
            "error": "",
            "telegram": {
                "busy": False,
                "ok": False,
                "verified": False,
                "ready": False,
                "message": "Не подключён",
                "chat_id": "",
            },
        }
        settings = self.load_settings()
        self._snapshot["profile"] = settings["profile"]
        self._snapshot["telegram"]["chat_id"] = settings["chat_id"]
        self._refresh_account(settings["profile"])

    @property
    def supports_secret_storage(self) -> bool:
        return self._token_store.status()["persistent_available"]

    def secret_storage_status(self):
        return self._token_store.status()

    def migration_status(self, source=None):
        return LegacyMigration(self.data_dir).status(source)

    def migrate_legacy(self, source, *, owner_lock=None):
        if self.get_snapshot().get("running"):
            raise ValueError("Сначала остановите приложение и прежнюю установку")
        return LegacyMigration(self.data_dir).migrate(source, owner_lock=owner_lock)

    def _clean(self, value):
        if isinstance(value, str):
            for token in self._secrets:
                value = value.replace(token, "<скрыто>")
            return re.sub(r"bot[0-9]+:[A-Za-z0-9_-]+", "bot<скрыто>", value)
        if isinstance(value, dict):
            return {k: self._clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._clean(v) for v in value]
        return value

    def load_settings(self) -> dict:
        result = {
            "profile": "guarded",
            "telegram_enabled": False,
            "chat_id": "",
            "remember_token": False,
            "token": "",
        }
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return result
            if raw.get("profile") in PROFILE_FILES:
                result["profile"] = raw["profile"]
            result["telegram_enabled"] = raw.get("telegram_enabled") is True
            result["chat_id"] = str(raw.get("chat_id", ""))
            if raw.get("remember_token") is True and os.name == "nt" and raw.get("token_dpapi"):
                try:
                    encrypted = base64.b64decode(raw["token_dpapi"], validate=True)
                    token = _dpapi(encrypted, decrypt=True).decode("utf-8")
                    if valid_token(token):
                        result["token"] = token
                        result["remember_token"] = True
                        with self._lock:
                            self._secrets.add(token)
                except (OSError, ValueError, RuntimeError, UnicodeError):
                    pass  # Moved/copied settings must never expose or invent credentials.
            elif (
                raw.get("remember_token") is True
                and raw.get("token_secret_ref") == "telegram-secrets.json"
            ):
                try:
                    saved = self._token_store.load() or {}
                    if valid_token(saved.get("token", "")):
                        result["token"] = saved["token"]
                        result["remember_token"] = True
                        with self._lock:
                            self._secrets.add(result["token"])
                except (OSError, ValueError, RuntimeError):
                    pass
        except (OSError, ValueError, TypeError):
            pass
        if not result["token"] and self._session_token:
            result["token"] = self._session_token
        return result

    def save_settings(self, settings: dict) -> dict:
        profile = settings.get("profile", "guarded")
        if profile not in PROFILE_FILES:
            raise ValueError("Доступны только paper-профили guarded, isolated, catalog и pro")
        token = str(settings.get("token", "")).strip()
        chat_id = str(settings.get("chat_id", "")).strip()
        if token and not valid_token(token):
            raise ValueError("Проверьте формат токена Telegram")
        if chat_id and not valid_chat_id(chat_id):
            raise ValueError("Проверьте Chat ID: число или @имя канала")
        remember = settings.get("remember_token", False) is True and bool(token)
        raw = {
            "version": 1,
            "profile": profile,
            "telegram_enabled": settings.get("telegram_enabled", False) is True,
            "chat_id": chat_id,
            "remember_token": remember and self.supports_secret_storage,
        }
        if token:
            with self._lock:
                self._secrets.add(token)
        if raw["remember_token"] and os.name == "nt":
            raw["token_dpapi"] = base64.b64encode(_dpapi(token.encode())).decode("ascii")
        elif raw["remember_token"]:
            if not self._token_store.save({"token": token}):
                raise RuntimeError("Защищённое сохранение токена недоступно")
            raw["token_secret_ref"] = "telegram-secrets.json"
        elif self._token_store.path.exists():
            self._token_store.delete()
        temporary = self.settings_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name != "nt":
            temporary.chmod(0o600)
        temporary.replace(self.settings_path)
        self._session_token = token
        with self._lock:
            self._snapshot["profile"] = profile
            self._snapshot["telegram"]["chat_id"] = chat_id
        self._refresh_account(profile)
        return {
            **raw,
            "token": token,
            "note": ""
            if self.supports_secret_storage
            else "Токен хранится только в памяти; автоматическое восстановление недоступно",
        }

    def _config(
        self,
        profile: str,
        telegram_enabled: bool = False,
        *,
        apply_strategy_parameters: bool = True,
    ):
        if profile not in PROFILE_FILES:
            raise ValueError("Доступны только виртуальные профили")
        cfg = load_config(self.project_root / "config" / PROFILE_FILES[profile])
        cfg = self.trading_preferences.apply(cfg)
        if apply_strategy_parameters:
            cfg = self.strategy_preferences.apply(cfg)
        return replace(
            cfg,
            state_path=self.data_dir / f"{profile}.sqlite3",
            log_dir=self._paths.log_dir / profile,
            kill_file=self.data_dir / "STOP",
            telegram_enabled=telegram_enabled,
        )

    def _refresh_account(self, profile: str) -> None:
        try:
            cfg = self._config(profile)
            account = (
                jsonable(read_status(cfg.state_path))
                if cfg.state_path.exists()
                else {
                    "cash": str(cfg.initial_balance),
                    "equity": str(cfg.initial_balance),
                    "positions": {},
                }
            )
            with self._lock:
                if not self._snapshot["running"]:
                    self._snapshot["account"] = account
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            with self._lock:
                self._snapshot["error"] = "Не удалось прочитать виртуальный счёт"

    def get_snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._snapshot)

    def get_events(self, after: int = 0) -> list[dict]:
        with self._lock:
            return copy.deepcopy([e for e in self._events if e["id"] > after])

    def add_event_listener(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def set_entries_paused(self, paused):
        marker = self.data_dir / "ENTRY_PAUSE"
        if paused:
            marker.touch(exist_ok=True)
        else:
            marker.unlink(missing_ok=True)
        self._event({"type": "entries_paused" if paused else "entries_resumed"})
        return bool(paused)

    def set_auto_entries_paused(self, paused):
        marker = self.data_dir / "AUTO_ENTRY_PAUSE"
        if paused:
            marker.touch(exist_ok=True)
        else:
            marker.unlink(missing_ok=True)
        self._event({"type": "automatic_entries_paused" if paused else "automatic_entries_resumed"})
        return bool(paused)

    def _event(self, event: dict) -> None:
        names = {
            "startup": "Бот запущен — виртуальная торговля",
            "shutdown": "Бот остановлен",
            "feed_up": "Поток рынка подключён",
            "feed_down": "Обрыв данных: переподключение",
            "paper_open": "Виртуальная позиция открыта",
            "paper_close": "Виртуальная позиция закрыта",
            "entry_skipped": "Вход пропущен проверкой риска",
            "signal": "Обнаружен сигнал",
            "risk_halt": "Сработало ограничение риска",
            "catalog_warmup": "История рынка готова к сканированию",
            "catalog_symbol_unavailable": "История недоступна: запланирована повторная проверка",
            "symbol_warmup_required": "Пропуск свечей: история рынка загружается заново",
            "paper_preview": "Демо: предпросмотр",
            "paper_automatic_policy_decision": "Демо: автоматическая проверка риска",
            "live_preview": "Walt: заявка подготовлена",
            "live_submitted": "Walt: запрос отправлен, ожидаем сверку",
            "live_halt": "Walt: автоматическая торговля остановлена",
            "live_signal_skipped": "Walt: сигнал не прошёл проверку",
        }
        with self._lock:
            event = self._clean(jsonable(event))
            self._event_number += 1
            self._events.append(
                {
                    "id": self._event_number,
                    "time": time.time(),
                    "type": event.get("type", "event"),
                    "message": names.get(event.get("type"), "Событие бота"),
                    "event": event,
                }
            )
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(copy.deepcopy(event))
            except Exception:
                pass  # Optional consumers cannot interrupt risk/market processing.

    def _on_status(self, status: dict) -> None:
        with self._lock:
            status = self._clean(jsonable(status))
            self._snapshot["health"] = status
            self._snapshot["account"] = status.get("account", self._snapshot["account"])
            self._snapshot["prices"] = status.get("prices", {})
            if self._snapshot["status"] != "Останавливается":
                self._snapshot["status"] = "Работает" if status.get("connected") else "Подключение"

    def _on_engine(self, engine: Engine | None) -> None:
        with self._lock:
            self._engine = engine

    def _manual_call(self, method: str, *arguments):
        """Serialize an owner request with feed/account updates on the engine loop."""
        with self._lock:
            engine, loop = self._engine, self._loop
            if (
                not self._snapshot["running"]
                or self._stop_requested
                or engine is None
                or loop is None
                or loop.is_closed()
                or not loop.is_running()
            ):
                raise ValueError("Для ручной идеи запустите бот и дождитесь подключения")
        arguments = copy.deepcopy(arguments)
        future = Future()

        def invoke() -> None:
            # A timed-out request that never started must never execute later.
            if not future.set_running_or_notify_cancel():
                return
            try:
                with self._lock:
                    if (
                        not self._snapshot["running"]
                        or self._stop_requested
                        or self._engine is not engine
                        or self._loop is not loop
                    ):
                        raise ValueError("Бот остановлен; ручная идея требует нового расчёта")
                    health = copy.deepcopy(self._snapshot["health"])
                if method == "open_manual":
                    signal, quote, request_id, maximum_quantity = arguments
                    result = engine.open_manual(
                        signal,
                        quote,
                        now_ms(),
                        request_id,
                        maximum_quantity,
                        health=health,
                    )
                elif method == "preview_manual":
                    result = engine.preview_manual(*arguments, now_ms(), health=health)
                elif method == "preview_ticket":
                    signal, quote, amount = arguments
                    result = engine.preview_ticket(
                        signal, quote, now_ms(), requested_amount=amount, health=health
                    )
                elif method == "open_ticket":
                    signal, quote, request_id, maximum, amount = arguments
                    result = engine.open_ticket(
                        signal,
                        quote,
                        now_ms(),
                        request_id,
                        maximum,
                        requested_amount=amount,
                        health=health,
                    )
                elif method == "preview_position_action":
                    action, symbol, quote, stop, target = arguments
                    result = engine.preview_position_action(
                        action, symbol, quote, now_ms(), stop=stop, target=target, health=health
                    )
                elif method == "confirm_position_action":
                    action, symbol, quote, request_id, expected, stop, target = arguments
                    result = engine.confirm_position_action(
                        action,
                        symbol,
                        quote,
                        now_ms(),
                        request_id,
                        expected,
                        stop=stop,
                        target=target,
                        health=health,
                    )
                else:
                    result = engine.validate_manual_source(*arguments, now_ms(), health=health)
                future.set_result(copy.deepcopy(result))
            except ValueError as exc:
                future.set_exception(exc)
            except Exception:
                future.set_exception(ValueError("Не удалось проверить ручную идею"))

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            invoke()
        else:
            try:
                loop.call_soon_threadsafe(invoke)
            except RuntimeError as exc:
                future.cancel()
                raise ValueError("Бот остановлен; ручная идея требует нового расчёта") from exc
        try:
            return future.result(timeout=MANUAL_DISPATCH_TIMEOUT_SECONDS)
        except FutureTimeoutError as exc:
            if future.cancel():
                raise ValueError(
                    "Истекло время ожидания: ручная операция отменена до запуска"
                ) from exc
            # An in-progress request may have committed. Never replay it here.
            raise ValueError(
                "Результат ручной операции пока неизвестен. Проверьте позиции и журнал; "
                "не повторяйте подтверждение"
            ) from exc

    def validate_manual_source(self, signal: Signal) -> None:
        self._manual_call("validate_manual_source", signal)

    def preview_manual(self, signal: Signal, quote: Quote) -> Position:
        return self._manual_call("preview_manual", signal, quote)

    def open_manual(self, signal: Signal, quote: Quote, request_id, maximum_quantity) -> dict:
        return self._manual_call("open_manual", signal, quote, request_id, maximum_quantity)

    def preview_ticket(self, signal: Signal, quote: Quote, requested_amount=None) -> Position:
        return self._manual_call("preview_ticket", signal, quote, requested_amount)

    def open_ticket(
        self, signal: Signal, quote: Quote, request_id, maximum_quantity, requested_amount=None
    ) -> dict:
        return self._manual_call(
            "open_ticket", signal, quote, request_id, maximum_quantity, requested_amount
        )

    def preview_position_action(self, action, symbol, quote: Quote, stop=None, target=None) -> dict:
        return self._manual_call("preview_position_action", action, symbol, quote, stop, target)

    def confirm_position_action(
        self, action, symbol, quote: Quote, request_id, expected_position, stop=None, target=None
    ) -> dict:
        return self._manual_call(
            "confirm_position_action",
            action,
            symbol,
            quote,
            request_id,
            expected_position,
            stop,
            target,
        )

    def _logger(self, profile: str, token: str) -> logging.Logger:
        cfg = self._config(profile)
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger(f"walt_breakout.desktop.{id(self)}.{time.time_ns()}")
        logger.setLevel(logging.INFO)
        logger.propagate = False

        class RedactingFormatter(JsonFormatter):
            def format(self, record):
                value = super().format(record)
                return value.replace(token, "<redacted>") if token else value

        handler = RotatingFileHandler(
            cfg.log_dir / "bot.jsonl", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        handler.setFormatter(RedactingFormatter())
        logger.addHandler(handler)
        return logger

    def start(
        self,
        profile: str = "guarded",
        telegram_enabled: bool = False,
        token: str = "",
        chat_id: str = "",
    ) -> bool:
        token, chat_id = token.strip(), chat_id.strip()
        self._config(profile, telegram_enabled)
        if telegram_enabled and (not valid_token(token) or not valid_chat_id(chat_id)):
            raise ValueError("Для уведомлений укажите токен Telegram и Chat ID")
        with self._lock:
            if self._snapshot["running"]:
                return False
            if token:
                self._secrets.add(token)
            self._stop_requested = False
            self._snapshot.update(
                running=True,
                status="Подключение",
                profile=profile,
                error="",
                demo=None,
                health={},
                prices={},
            )
            self._thread = threading.Thread(
                target=self._worker,
                args=(profile, telegram_enabled, token, chat_id),
                daemon=True,
                name="paper-bot-worker",
            )
            self._thread.start()
        return True

    def _worker(self, profile: str, enabled: bool, token: str, chat_id: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        logger = None
        try:
            logger = self._logger(profile, token)
            cfg = self._config(profile, enabled)
            task = loop.create_task(
                run_bot(
                    cfg,
                    logger,
                    on_event=self._event,
                    on_status=self._on_status,
                    on_engine=self._on_engine,
                    telegram_token=token,
                    telegram_chat_id=chat_id,
                )
            )
            with self._lock:
                self._loop, self._task = loop, task
                if self._stop_requested:
                    task.cancel()
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            with self._lock:
                self._snapshot["error"] = f"Не удалось продолжить работу ({type(exc).__name__})"
            self._event({"type": "error", "reason": type(exc).__name__})
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            if logger is not None:
                for handler in list(logger.handlers):
                    handler.close()
                    logger.removeHandler(handler)
            with self._lock:
                self._loop = self._task = None
                self._engine = None
                self._snapshot["running"] = False
                self._snapshot["status"] = "Ошибка" if self._snapshot["error"] else "Остановлен"
                self._snapshot["health"]["connected"] = False
            self._refresh_account(profile)

    def stop(self) -> bool:
        with self._lock:
            if not self._snapshot["running"]:
                return False
            if self._stop_requested:
                return True
            self._stop_requested = True
            self._snapshot["status"] = "Останавливается"
            if self._loop is not None and self._task is not None:
                try:
                    self._loop.call_soon_threadsafe(self._task.cancel)
                except RuntimeError:
                    pass  # The worker can finish between the UI poll and this request.
        return True

    def run_demo(self) -> bool:
        with self._lock:
            if self._snapshot["running"]:
                return False
            self._snapshot.update(running=True, status="Демо", error="", demo=None)

        def worker():
            try:
                path = self.data_dir / f"demo-{time.time_ns()}.sqlite3"
                result = run_approval_demo(self._config("isolated"), path)
                for event in result["events"]:
                    self._event(event)
                with self._lock:
                    self._snapshot["demo"] = result
            except Exception as exc:
                with self._lock:
                    self._snapshot["error"] = f"Демо не завершено ({type(exc).__name__})"
            finally:
                with self._lock:
                    self._snapshot["running"] = False
                    self._snapshot["status"] = (
                        "Ошибка" if self._snapshot["error"] else "Демо завершено"
                    )

        self._thread = threading.Thread(target=worker, daemon=True, name="paper-demo-worker")
        self._thread.start()
        return True

    def _telegram_job(
        self, token: str, chat_id: str, *, send_test: bool, detect_chat: bool = False
    ) -> bool:
        token, chat_id = token.strip(), chat_id.strip()
        if not valid_token(token):
            raise ValueError("Укажите действительный формат токена Telegram")
        if send_test and not valid_chat_id(chat_id):
            raise ValueError("Для тестового сообщения нужен Chat ID")
        with self._lock:
            if self._snapshot["telegram"]["busy"]:
                return False
            self._secrets.add(token)
            self._snapshot["telegram"].update(busy=True, message="Проверка Telegram…")

        def worker():
            result = {
                "busy": False,
                "ok": False,
                "verified": False,
                "ready": False,
                "chat_id": chat_id,
                "message": "Не удалось проверить Telegram",
            }
            try:
                base = f"https://api.telegram.org/bot{token}/"
                me = post_json(base + "getMe", {}, timeout=8)
                if not isinstance(me, dict) or not me.get("ok"):
                    raise ValueError("Telegram rejected token")
                username = str(me.get("result", {}).get("username", "бот"))
                result.update(verified=True, username=username)
                if detect_chat:
                    updates = post_json(
                        base + "getUpdates", {"timeout": 0, "limit": 100}, timeout=8
                    )
                    if not isinstance(updates, dict) or not updates.get("ok"):
                        raise ValueError("Cannot read updates")
                    chats = [u.get("message", {}) for u in updates.get("result", [])]
                    chats = [
                        m
                        for m in chats
                        if m.get("chat", {}).get("type") == "private"
                        and str(m.get("text", "")).split(" ")[0] == "/start"
                    ]
                    if chats:
                        result["chat_id"] = str(chats[-1]["chat"]["id"])
                    else:
                        result["message"] = f"@{username}: отправьте /start и повторите поиск"
                ready = valid_chat_id(result["chat_id"])
                result.update(ready=ready, ok=ready)
                if send_test:
                    sent = post_json(
                        base + "sendMessage",
                        {
                            "chat_id": result["chat_id"],
                            "text": "PAPER ONLY | Тест Walt Breakout. Виртуальные сделки.",
                        },
                        timeout=8,
                    )
                    if not isinstance(sent, dict) or not sent.get("ok"):
                        raise ValueError("Cannot send message")
                    result["message"] = f"@{username}: тестовое сообщение отправлено"
                elif ready:
                    result["message"] = f"@{username}: подключение проверено, Chat ID указан"
                elif result["message"] == "Не удалось проверить Telegram":
                    result["message"] = (
                        f"@{username}: токен проверен. Для уведомлений нужен Chat ID"
                    )
            except Exception:
                result.update(
                    ok=False,
                    ready=False,
                    message="Проверка не удалась. Проверьте токен, сеть и доступ бота к чату",
                )
            with self._lock:
                self._snapshot["telegram"] = self._clean(result)

        self._tg_thread = threading.Thread(target=worker, daemon=True, name="telegram-check")
        self._tg_thread.start()
        return True

    def test_telegram(self, token: str, chat_id: str = "", send_test: bool = False) -> bool:
        return self._telegram_job(token, chat_id, send_test=send_test)

    def detect_telegram_chat(self, token: str) -> bool:
        return self._telegram_job(token, "", send_test=False, detect_chat=True)
