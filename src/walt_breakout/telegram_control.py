"""Owner-only Telegram control panel. No secrets or control by unknown chats."""

from __future__ import annotations

import copy
import hashlib
import html as html_module
import ipaddress
import json
import queue
import secrets
import threading
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from .http import post_json
from .store import ProcessLock

_STARTUP_FAILURES = {
    "owner": (
        "owner_id_invalid",
        "Для управления нужен положительный числовой ID вашего личного чата.",
    ),
    "token": (
        "token_missing",
        "Сначала сохраните токен Telegram-бота.",
    ),
    "configure": (
        "network_configuration_failed",
        "Пульт не запущен: не удалось настроить сетевой модуль Telegram. Повторите включение.",
    ),
    "lock": (
        "control_lock_unavailable",
        "Пульт не запущен: проверьте, что другая копия приложения не использует этот пульт.",
    ),
    "getMe": (
        "bot_verification_failed",
        "Пульт не запущен: не удалось проверить бота. Проверьте токен и подключение к Telegram.",
    ),
    "getWebhookInfo": (
        "webhook_check_failed",
        "Пульт не запущен: не удалось проверить webhook Telegram через сетевой модуль. "
        "Повторите включение после проверки подключения.",
    ),
    "webhook_present": (
        "webhook_present",
        "У этого бота уже настроен webhook. Используйте отдельного бота.",
    ),
    "setMyCommands": (
        "command_registration_failed",
        "Пульт не запущен: Telegram не подтвердил настройку меню команд. Проверьте личный Chat ID.",
    ),
    "sendMessage": (
        "owner_delivery_failed",
        "Пульт не запущен: не удалось отправить сообщение владельцу. "
        "Отправьте /start своему боту и проверьте личный Chat ID.",
    ),
    "dispatcher": (
        "dispatcher_unavailable",
        "Пульт не запущен: предыдущая команда ещё завершается. Повторите включение.",
    ),
    "getUpdates": (
        "polling_failed",
        "Не удалось получить команды Telegram. Проверьте сеть и отсутствие второй копии бота; "
        "повторяем подключение.",
    ),
    "settings": (
        "settings_save_failed",
        "Пульт не запущен: не удалось сохранить настройки управления на этом компьютере.",
    ),
}


class _TelegramRequestError(RuntimeError):
    def __init__(self, code=None):
        super().__init__("Telegram отклонил запрос")
        self.telegram_code = code if type(code) is int and 100 <= code <= 599 else None


def configure_go_telegram(token, owner, *, enabled=True):
    """Configure the local Go verifier; legacy mode has no Mini App URL."""
    try:
        from .go_transport import configure_telegram
    except ImportError:
        return None
    return configure_telegram(token, owner, enabled=enabled)


def public_miniapp_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(ord(character) <= 32 for character in value) or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
            or host == "localhost"
            or host.endswith((".localhost", ".local"))
        ):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
    except ValueError:
        return None
    return value


class TelegramControl:
    def __init__(self, api, data_dir):
        self.api = api
        self.path = Path(data_dir) / "telegram-control.json"
        self._state_lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._token = ""
        self._miniapp_url = None
        self._owner = 0
        self._offset = 0
        self._session = secrets.token_hex(4)
        self._started_at = int(time.time())
        self._notifications = queue.Queue(maxsize=30)
        self._draft = None
        self._actions = {}
        self._callback_binding = None
        self._run_preview = None
        self._draft_lock = threading.RLock()
        self._dispatch_lock = threading.RLock()
        self._dispatch_context = threading.local()
        self._dispatch_epoch = 0
        self._dispatch_stop = threading.Event()
        self._dispatch_threads = ()
        self._inbox = queue.Queue(maxsize=16)
        self._urgent = queue.Queue(maxsize=1)
        self._urgent_done = threading.Event()
        self._urgent_done.set()
        self._received = set()
        self._received_order = deque(maxlen=512)
        self._state = {
            "enabled": False,
            "running": False,
            "status": "stopped",
            "stage": "stopped",
            "error_code": None,
            "error_class": None,
            "telegram_error_code": None,
            "owner_id": None,
            "username": "",
            "message": "Управление Telegram выключено",
            "miniapp_available": False,
        }
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self._owner = int(saved.get("owner_id", 0))
            self._offset = int(saved.get("offset", 0))
            self._state.update(enabled=saved.get("enabled") is True, owner_id=self._owner or None)
        except (OSError, ValueError, TypeError):
            pass

    def snapshot(self):
        with self._state_lock:
            return dict(self._state)

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {"enabled": self._state["enabled"], "owner_id": self._owner, "offset": self._offset}
            ),
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def _request(self, method, payload, timeout=12):
        result = post_json(
            f"https://api.telegram.org/bot{self._token}/{method}", payload, timeout=timeout
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise _TelegramRequestError(
                result.get("error_code") if isinstance(result, dict) else None
            )
        return result.get("result")

    def _stage(self, stage):
        with self._state_lock:
            self._state["stage"] = stage

    def _failure(self, stage, error=None, *, fatal=True):
        code, message = _STARTUP_FAILURES[stage]
        error_class = next(
            (
                name
                for kind, name in (
                    (OSError, "OSError"),
                    (ValueError, "ValueError"),
                    (RuntimeError, "RuntimeError"),
                    (TypeError, "TypeError"),
                    (KeyError, "KeyError"),
                )
                if isinstance(error, kind)
            ),
            None,
        )
        with self._state_lock:
            self._state.update(
                status="error" if fatal else "reconnecting",
                stage=stage,
                error_code=code,
                error_class=error_class,
                telegram_error_code=(
                    error.telegram_code if isinstance(error, _TelegramRequestError) else None
                ),
                message=message,
            )

    def enable(self, token, owner):
        if (self._thread and self._thread.is_alive()) or any(
            thread.is_alive() for thread in self._dispatch_threads
        ):
            with self._state_lock:
                self._state.update(
                    error_code="already_running",
                    error_class=None,
                    telegram_error_code=None,
                    message="Telegram-пульт уже работает. Откройте /menu в своём боте.",
                )
            raise ValueError("Telegram-пульт уже работает")
        try:
            owner = int(str(owner))
            if owner <= 0:
                raise ValueError
        except ValueError:
            self._failure("owner", ValueError())
            raise ValueError("Для управления нужен числовой ID личного чата") from None
        if not token:
            self._failure("token", ValueError())
            raise ValueError("Сначала сохраните токен Telegram-бота")
        with self._state_lock:
            self._state.update(
                status="starting",
                stage="configure",
                error_code=None,
                error_class=None,
                telegram_error_code=None,
            )
        try:
            miniapp_url = configure_go_telegram(token, owner, enabled=True)
            self._miniapp_url = public_miniapp_url(miniapp_url)
            if miniapp_url is not None and self._miniapp_url is None:
                configure_go_telegram("", 0, enabled=False)
        except (OSError, RuntimeError, ValueError) as exc:
            self._failure("configure", exc)
            raise
        self._token, self._owner = token, owner
        self._stop.clear()
        self._session = secrets.token_hex(4)
        self._started_at = int(time.time())
        self._clear_draft()
        self._actions.clear()
        self._run_preview = None
        with self._state_lock:
            self._state.update(
                enabled=True,
                owner_id=owner,
                message="Подключаем Telegram-пульт",
                miniapp_available=self._miniapp_url is not None,
            )
            try:
                self._save()
            except (OSError, ValueError, TypeError) as exc:
                self._failure("settings", exc)
                raise
        self._thread = threading.Thread(target=self._run, daemon=True, name="telegram-control")
        self._thread.start()
        return self.snapshot()

    def disable(self):
        self._stop.set()
        self._stop_dispatcher()
        with self._state_lock:
            self._state.update(
                enabled=False,
                status="stopped",
                stage="stopped",
                error_code=None,
                error_class=None,
                telegram_error_code=None,
                message="Управление Telegram выключено",
            )
            self._save()
        self._revoke_miniapp()
        return self.snapshot()

    def _revoke_miniapp(self):
        self._miniapp_url = None
        with self._state_lock:
            self._state["miniapp_available"] = False
        try:
            configure_go_telegram("", 0, enabled=False)
        except (OSError, RuntimeError, ValueError):
            # The Go transport closes its listener on a failed revocation.
            with self._state_lock:
                self._state["message"] = "Сетевая часть отключена; Mini App недоступен"

    def _button(self, text, action):
        alias = "x:" + secrets.token_hex(8)
        self._actions[alias] = {
            "action": action,
            "expires_at": time.time() + 120,
            "binding": copy.deepcopy(self._callback_binding) if self._mutating(action) else None,
            "requires_binding": self._mutating(action)
            and callable(getattr(self.api, "trading_settings", None)),
        }
        while len(self._actions) > 512:
            self._actions.pop(next(iter(self._actions)))
        value = f"d:{self._session}:{alias}"
        return {"text": text, "callback_data": value}

    @staticmethod
    def _mutating(action):
        return action not in {"stop", "pause", "paper_stop"} and (
            action in {"exchange_enable", "paper_run", "analyze"}
            or action.startswith(
                ("run-confirm:", "risk-select:", "risk-reset-confirm:", "slots:", "confirm:", "w:")
            )
        )

    @staticmethod
    def _binding(snapshot):
        settings = snapshot.get("trading_settings") if isinstance(snapshot, dict) else None
        if not isinstance(settings, dict) or type(settings.get("revision")) is not int:
            return None
        try:
            policy = {
                key: settings.get(key)
                for key in ("revision", "profile_id", "strategy_mode", "risk", "max_positions")
            }
            fingerprint = hashlib.sha256(
                json.dumps(policy, sort_keys=True, allow_nan=False).encode()
            ).hexdigest()
            return {
                "revision": settings["revision"],
                "fingerprint": fingerprint,
                "authorization_binding": copy.deepcopy(settings.get("authorization_binding")),
            }
        except (ValueError, TypeError):
            return None

    def _menu(self):
        b = self._button
        menu = {
            "inline_keyboard": [
                [b("Торговля", "trade"), b("Автобот", "autobot")],
                [b("Счёт", "account"), b("Позиции", "positions")],
                [b("Рынки", "markets:0"), b("История", "history")],
                [b("Статус", "status"), b("Риск и лимиты", "risk")],
                [b("Предпросмотры", "pending"), b("Помощь", "help")],
            ]
        }
        if url := public_miniapp_url(self._miniapp_url):
            menu["inline_keyboard"].append([{"text": "Открыть терминал", "web_app": {"url": url}}])
        return menu

    def _send(self, text, keyboard=None):
        if not self._runtime_valid():
            return None
        # Plain text deliberately avoids interpretation of remote HTML/Markdown.
        return self._request(
            "sendMessage",
            {
                "chat_id": self._owner,
                "text": (str(text).replace(self._token, "<скрыто>") if self._token else str(text))[
                    :3900
                ],
                "reply_markup": keyboard or self._menu(),
                "protect_content": True,
            },
        )

    @staticmethod
    def _h(value):
        """Escape backend data before placing it into an HTML-formatted card."""
        return html_module.escape(str(value), quote=False)

    def _send_html(self, markup, keyboard=None):
        if not self._runtime_valid():
            return None
        safe = markup.replace(self._token, "&lt;скрыто&gt;") if self._token else markup
        return self._request(
            "sendMessage",
            {
                "chat_id": self._owner,
                "text": safe[:3900],
                "parse_mode": "HTML",
                "reply_markup": keyboard or self._menu(),
                "protect_content": True,
            },
        )

    def _clear_draft(self):
        with self._draft_lock:
            draft, self._draft = self._draft, None
        if draft and draft.get("preview", {}).get("id"):
            try:
                self.api.exchange_cancel(draft["preview"]["id"])
            except (OSError, ValueError, RuntimeError, AttributeError):
                pass

    @staticmethod
    def _risk_percent(risk, key):
        try:
            number = Decimal(str(risk[key]))
            return format(number * 100, "g") + "%" if number.is_finite() else "—"
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return "—"

    def _ask_autobot_start(self):
        self._run_preview = None
        if not callable(getattr(self.api, "autobot_preview", None)):
            self._send("Для подтверждения запуска обновите приложение. Автобот не запускался.")
            return
        response = self._call_api("autobot_preview")
        if not isinstance(response, dict):
            response = {"ok": False}
        preview = response.get("preview") if isinstance(response, dict) else None
        now = int(time.time() * 1000)
        if (
            not response.get("ok")
            or not isinstance(preview, dict)
            or not isinstance(preview.get("id"), str)
            or not preview["id"]
            or type(preview.get("expires_ms")) is not int
            or preview["expires_ms"] <= now
            or self._callback_binding is None
            or preview.get("policy_revision") != self._callback_binding["revision"]
            or not preview.get("account_binding")
            or preview["account_binding"] != self._callback_binding["authorization_binding"]
        ):
            self._send(
                response.get("message")
                or "Не подтверждены политика и авторизация Walt. Подключите счёт и повторите /run."
            )
            return
        policy = preview.get("policy")
        if not isinstance(policy, dict) or not isinstance(policy.get("risk"), dict):
            self._send(
                "Не получены точные параметры запуска. Повторите /run после обновления состояния."
            )
            return
        self._run_preview = copy.deepcopy(preview)
        self._run_preview["expires_ms"] = min(preview["expires_ms"], now + 120_000)
        risk = policy["risk"]
        profile = {"low": "Низкий", "medium": "Средний", "high": "Высокий"}.get(
            policy.get("profile_id"), policy.get("profile_id", "Свой")
        )
        self._send(
            "Подтвердите запуск Walt — реальные средства\n"
            f"Профиль: {profile} · версия {preview['policy_revision']}\n"
            f"Стратегия: {policy.get('strategy_mode', '—')}\n"
            f"Выделенный капитал: {risk.get('capital_limit', '—')}\n"
            f"Риск входа: {self._risk_percent(risk, 'per_trade_pct')}\n"
            f"Общий риск: {self._risk_percent(risk, 'total_risk_pct')}\n"
            f"Дневной убыток: {self._risk_percent(risk, 'daily_loss_pct')}\n"
            f"Максимальная просадка: {self._risk_percent(risk, 'max_drawdown_pct')}\n"
            f"Резерв: {risk.get('reserve_quote', '—')} · плечо 1×\n"
            f"Позиций: до {risk.get('max_positions', policy.get('max_positions', '—'))}\n"
            f"Автовозобновление: {'включено' if preview.get('auto_resume') else 'выключено'}\n"
            "Подтверждение действует до двух минут для показанной политики и авторизации.",
            {
                "inline_keyboard": [
                    [self._button("Подтвердить запуск Walt", "run-confirm:" + preview["id"])],
                    [self._button("Отмена", "autobot")],
                ]
            },
        )

    def _risk_profiles(self):
        response = self._call_api("risk_profiles")
        if not isinstance(response, dict):
            response = {"ok": False}
        value = response.get("result") if isinstance(response, dict) else None
        if (
            not response.get("ok")
            or not isinstance(value, dict)
            or type(value.get("revision")) is not int
        ):
            self._send(
                response.get("message") or "Профили недоступны. Проверьте политику в приложении."
            )
            return
        selected = value.get("profile_id")
        profiles = value.get("profiles")
        if selected not in {"low", "medium", "high"} or not isinstance(profiles, list):
            self._send("Не получен подтверждённый каталог профилей риска.")
            return
        names = {"low": "Низкий", "medium": "Средний", "high": "Высокий"}
        lines, keyboard = [f"Профили риска · версия {value['revision']}"], []
        for identifier in ("low", "medium", "high"):
            item = next(
                (row for row in profiles if isinstance(row, dict) and row.get("id") == identifier),
                None,
            )
            if not item or not isinstance(item.get("risk"), dict):
                self._send("Каталог профилей риска неполон. Откройте настройки приложения.")
                return
            risk = item["risk"]
            lines.append(
                f"{names[identifier]}{' · выбран' if selected == identifier else ''}: "
                f"вход {self._risk_percent(risk, 'per_trade_pct')}, "
                f"общий {self._risk_percent(risk, 'total_risk_pct')}, "
                f"капитал {risk.get('capital_limit', '—')}, "
                f"позиций {risk.get('max_positions', '—')}"
            )
            keyboard.append(
                [
                    self._button(
                        "Выбрать: " + names[identifier],
                        f"risk-select:{identifier}:{value['revision']}",
                    )
                ]
            )
        lines.append("Выбор и сброс применяются после остановки. Они не запускают торговлю.")
        keyboard.extend(
            [
                [
                    self._button(
                        "Сбросить выбранный профиль",
                        f"risk-reset-ask:{selected}:{value['revision']}",
                    )
                ],
                [self._button("Меню", "menu")],
            ]
        )
        self._send("\n".join(lines), {"inline_keyboard": keyboard})

    def _new_draft(self, values=None, phase="mode"):
        self._clear_draft()
        self._draft = {
            "id": secrets.token_hex(4),
            "phase": phase,
            "expires_at": time.time() + 300,
            "values": values or {"action": "open"},
            "session": self._session,
        }
        return self._draft

    def _draft_button(self, label, action):
        return self._button(label, f"w:{self._draft['id']}:{action}")

    def _draft_keyboard(self, rows=()):
        return {
            "inline_keyboard": [
                *rows,
                [self._draft_button("Отменить заявку", "cancel")],
            ]
        }

    def _draft_expired(self):
        if self._draft and (
            self._draft["expires_at"] <= time.time() or self._draft.get("session") != self._session
        ):
            self._clear_draft()
            return True
        return False

    @staticmethod
    def _number(text):
        raw = str(text).strip().replace(",", ".")
        if len(raw) > 40:
            raise ValueError("Введите положительное число без обозначения валюты.")
        try:
            value = Decimal(raw)
        except InvalidOperation:
            raise ValueError("Введите положительное число, например 1.25.") from None
        if not value.is_finite() or not Decimal("1e-18") <= value <= Decimal("1e12"):
            raise ValueError("Введите конечное положительное число в допустимом диапазоне.")
        return format(value.normalize(), "f")

    @staticmethod
    def _catalog(snapshot):
        symbols = [r.get("symbol") for r in snapshot.get("market", {}).get("catalog", [])]
        return sorted({s for s in symbols if isinstance(s, str) and s}) or [
            "BTC",
            "ETH",
            "HYPE",
            "SOL",
        ]

    def _choose_market(self, snapshot, query=""):
        symbols = self._catalog(snapshot)
        query = query.strip().upper()
        matches = (
            [s for s in symbols if query in s.upper()]
            if query
            else [s for s in ("BTC", "ETH", "SOL", "HYPE") if s in symbols]
        )
        rows = [
            [self._draft_button(s, "symbol:" + s) for s in matches[i : i + 2]]
            for i in range(0, min(10, len(matches)), 2)
        ]
        self._send(
            (
                "Выберите инструмент или отправьте его название для поиска по всему каталогу."
                if matches
                else "Совпадений нет. Отправьте другое название инструмента."
            ),
            self._draft_keyboard(rows),
        )

    def _begin_trade(self):
        self._new_draft()
        self._send(
            "Новая рыночная заявка\nВыберите счёт. Walt использует реальные средства "
            "отдельного счёта агента; Paper — виртуальные. Каждая ручная заявка "
            "открывается только после отдельного подтверждения.",
            self._draft_keyboard(
                [
                    [self._draft_button("Walt · реальные средства", "mode:walt")],
                    [self._draft_button("Paper · виртуальные средства", "mode:paper")],
                ]
            ),
        )

    def _permission(self):
        self._draft["phase"] = "permission"
        self._send(
            "Для ручной торговли подключите Walt с торговым разрешением в приложении. "
            "Кнопка ниже разрешает предпросмотры; она не запускает автобот и не открывает позицию.",
            self._draft_keyboard(
                [
                    [self._draft_button("Подключить Walt", "connect")],
                    [self._draft_button("Разрешить ручную торговлю", "enable")],
                ]
            ),
        )

    def _prepare_draft(self):
        draft = self._draft
        if not draft or draft["phase"] not in {"target", "prepare", "retry"}:
            return
        draft["phase"] = "preparing"
        try:
            response = self._call_api("exchange_preview", dict(draft["values"]))
        except (OSError, ValueError, RuntimeError):
            response = {
                "ok": False,
                "message": "Не удалось получить предпросмотр. Заявка не отправлена.",
            }
        if not self._runtime_valid():
            preview = response.get("preview", {}) if isinstance(response, dict) else {}
            if isinstance(preview, dict) and preview.get("id"):
                try:
                    self.api.exchange_cancel(preview["id"])
                except (OSError, ValueError, RuntimeError):
                    pass
            if self._draft is draft:
                self._draft = None
            return
        if not isinstance(response, dict):
            response = {"ok": False}
        preview = response.get("preview", {})
        if not isinstance(preview, dict):
            preview = {}
        valid = (
            response.get("ok") is True
            and isinstance(preview, dict)
            and isinstance(preview.get("id"), str)
            and preview.get("mode") == draft["values"]["mode"]
            and preview.get("kind") == draft["values"]["action"]
            and preview.get("symbol") == draft["values"]["symbol"]
            and (
                draft["values"]["action"] != "open"
                or preview.get("side") == draft["values"]["side"]
            )
            and type(preview.get("expires_ms")) is int
            and preview["expires_ms"] > time.time() * 1000
        )
        if not valid:
            if preview.get("id"):
                try:
                    self.api.exchange_cancel(preview["id"])
                except (OSError, ValueError, RuntimeError):
                    pass
            draft["phase"] = "retry"
            self._send(
                response.get("message") or "Нет действующего предпросмотра выбранной заявки.",
                self._draft_keyboard(
                    [
                        [self._draft_button("Проверить снова", "preview")],
                        [self._button("Счёт и подключение", "account")],
                        [self._button("Запустить данные Paper", "analyze")],
                    ]
                ),
            )
            return
        draft["preview"], draft["phase"] = preview, "review"
        names = {"open": "Открытие", "close": "Закрытие", "protect": "Изменение SL/TP"}
        mode = "Walt · реальные средства" if preview["mode"] == "walt" else "Paper · виртуальные"
        warnings = "\n".join(
            w if isinstance(w, str) else str(w.get("description") or w.get("message") or "")
            for w in (preview.get("warnings") or [])[:5]
            if isinstance(w, str | dict)
        )
        self._send(
            f"{names[preview['kind']]} · {mode}\n"
            f"{preview['symbol']} {str(preview.get('side', '')).upper()}\n"
            f"Маржа: {preview.get('amount', '—')}\n"
            f"Количество: {preview.get('quantity', preview.get('estimated_base', '—'))}\n"
            f"Референс: {preview.get('reference', '—')}\n"
            f"SL: {preview.get('stop', '—')} · TP: {preview.get('target', '—')}\n"
            f"Расчётный риск: {preview.get('estimated_risk', '—')}\n"
            f"Осталось: {max(0, int(preview['expires_ms'] / 1000 - time.time()))} с\n"
            + (warnings + "\n" if warnings else "")
            + "Проверьте параметры. Подтверждение отправит именно эту операцию.",
            self._draft_keyboard(
                [
                    [
                        self._draft_button(
                            "Подтвердить в Walt"
                            if preview["mode"] == "walt"
                            else "Подтвердить Paper",
                            "confirm",
                        )
                    ]
                ]
            ),
        )

    def _wizard_action(self, action, snapshot):
        if not action.startswith("w:"):
            return False
        parts = action.split(":", 2)
        if len(parts) != 3 or self._draft_expired() or not self._draft:
            self._send("Заявка устарела. Откройте «Торговля» и создайте новую.")
            return True
        _, ident, step = parts
        draft = self._draft
        if ident != draft["id"]:
            self._send("Это кнопка предыдущей заявки. Используйте последнее сообщение.")
            return True
        phase, values = draft["phase"], draft["values"]
        if step == "cancel":
            self._clear_draft()
            self._send("Ручная заявка отменена.")
        elif step.startswith("mode:") and phase == "mode":
            mode = step.partition(":")[2]
            if mode not in {"walt", "paper"}:
                return True
            values["mode"] = mode
            if mode == "walt" and not snapshot.get("live", {}).get("enabled"):
                self._permission()
            else:
                draft["phase"] = "symbol"
                self._choose_market(snapshot)
        elif step in {"connect", "enable"} and phase == "permission":
            method = "exchange_connect" if step == "connect" else "exchange_enable"
            result = self._call_api(method)
            if step == "enable" and result.get("ok"):
                draft["phase"] = "symbol"
                self._choose_market(self.api.get_state(0))
            else:
                self._send(
                    result.get("message") or "Завершите подключение в приложении.",
                    self._draft_keyboard(
                        [
                            [self._draft_button("Разрешить ручную торговлю", "enable")],
                        ]
                    ),
                )
        elif step.startswith("symbol:") and phase == "symbol":
            symbol = step.partition(":")[2]
            if symbol not in self._catalog(snapshot):
                self._send("Инструмент отсутствует в каталоге.")
                return True
            values["symbol"], draft["phase"] = symbol, "side"
            self._send(
                f"{symbol} · выберите направление.",
                self._draft_keyboard(
                    [
                        [
                            self._draft_button("Купить / Long", "side:long"),
                            self._draft_button("Продать / Short", "side:short"),
                        ]
                    ]
                ),
            )
        elif step.startswith("side:") and phase == "side":
            side = step.partition(":")[2]
            if side not in {"long", "short"}:
                return True
            values["side"], draft["phase"] = side, "amount"
            self._send(
                "Введите маржу в валюте счёта или выберите расчёт по риску. "
                "Введённая сумма может только уменьшить допустимый размер.",
                self._draft_keyboard([[self._draft_button("Рассчитать по риску", "risk")]]),
            )
        elif step == "risk" and phase == "amount":
            values["amount"], draft["phase"] = "", "stop"
            self._ask_stop()
        elif step == "preview" and phase == "retry":
            self._prepare_draft()
        elif step == "confirm" and phase == "review":
            if not self._runtime_valid():
                return True
            preview = draft.get("preview", {})
            self._draft = None  # Consume before any network call; never retry an uncertain send.
            if preview.get("expires_ms", 0) <= time.time() * 1000:
                try:
                    self.api.exchange_cancel(preview["id"])
                except (OSError, ValueError, RuntimeError):
                    pass
                self._send("Предпросмотр истёк. Создайте новую заявку.")
                return True
            try:
                response = self._call_api("exchange_confirm", preview["id"])
                self._send(
                    response.get("message")
                    or response.get("result", {}).get("message")
                    or (
                        "Операция принята. Проверьте позиции и историю."
                        if response.get("ok")
                        else "Операция не выполнена. Проверьте позиции."
                    )
                )
            except (OSError, ValueError, RuntimeError):
                self._send(
                    "Результат запроса неизвестен. Проверьте позиции и историю. "
                    "Повторное подтверждение запрещено."
                )
        else:
            self._send("Этот шаг уже завершён. Используйте последнее сообщение.")
        return True

    def _ask_stop(self):
        self._send(
            "Введите цену stop-loss, например 98.50. Нужна цена, а не процент.",
            self._draft_keyboard(),
        )

    def _wizard_text(self, text):
        if self._draft_expired():
            self._send("Время заполнения заявки истекло. Откройте «Торговля» заново.")
            return True
        if not self._draft:
            return False
        draft, snapshot = self._draft, self.api.get_state(0)
        phase, values = draft["phase"], draft["values"]
        if phase == "symbol":
            symbol = text.strip().upper()
            if symbol in self._catalog(snapshot):
                return self._wizard_action(f"w:{draft['id']}:symbol:{symbol}", snapshot)
            self._choose_market(snapshot, text)
            return True
        if phase not in {"amount", "stop", "target"}:
            self._send("Для этого шага нажмите кнопку в последнем сообщении.")
            return True
        try:
            value = self._number(text)
        except ValueError as exc:
            self._send(str(exc), self._draft_keyboard())
            return True
        values[phase] = value
        if phase == "amount":
            draft["phase"] = "stop"
            self._ask_stop()
        elif phase == "stop":
            draft["phase"] = "target"
            self._send(
                "Введите цену take-profit. Перед отправкой появится предпросмотр.",
                self._draft_keyboard(),
            )
        else:
            self._prepare_draft()
        return True

    def _begin_position(self, action, mode, symbol, snapshot):
        positions = (
            snapshot.get("live", {}).get("account", {}).get("positions", [])
            if mode == "walt"
            else snapshot.get("bot", {}).get("account", {}).get("positions", {})
        )
        exists = (
            any(p.get("contract_base_asset") == symbol for p in positions)
            if isinstance(positions, list)
            else symbol in positions
        )
        if mode not in {"walt", "paper"} or not exists:
            self._send("Позиция уже закрыта или недоступна. Обновите список.")
            return
        self._new_draft(
            {"action": action, "mode": mode, "symbol": symbol},
            "prepare" if action == "close" else "stop",
        )
        if action == "close":
            self._prepare_draft()
        else:
            self._ask_stop()

    def _status(self, snapshot):
        b, live = snapshot["bot"], snapshot.get("live", {})
        account = live.get("account", {})
        a = b.get("health", {}).get("analysis", {})
        connection = live.get("connection", {})
        linked = "● подключён" if connection.get("connected") else "○ не подключён"
        automatic = "● включена" if live.get("automatic") else "○ выключена"
        available = self._h(
            account.get("available") if account.get("available") is not None else "—"
        )
        currency = self._h(account.get("currency") or "")
        scanner = self._h(b.get("status", "—"))
        blocker = self._h(live.get("entry_blocker") or live.get("message") or "—")
        return (
            "<b>◆ Breakout Desk</b>\n"
            "<i>Пульт исполнителя · доступ только владельцу</i>\n\n"
            f"▣ <b>Walt:</b> {linked}\n"
            f"◈ <b>Автоторговля:</b> {automatic}\n"
            f"◇ <b>Доступно:</b> <code>{available}</code> {currency}\n"
            f"▪ <b>Реальных позиций:</b> {len(account.get('positions', []))}\n"
            f"◉ <b>Сканер:</b> {scanner} · история "
            f"{a.get('analyzed_count', 0)}/{a.get('universe_count', 99)}\n"
            f"ℹ️ <b>Состояние:</b> {blocker}"
        )

    def _pending(self, live):
        pending = live.get("pending", [])
        if not pending:
            self._send("Нет операций, ожидающих ручного подтверждения.")
            return
        for p in pending:
            if p.get("manual_only"):
                self._send(
                    f"Ручная идея {p['symbol']}: подтвердите её в окне приложения, "
                    "где повторно проверяются свежесть свечи и котировка."
                )
                continue
            text = (
                f"Реальная операция Walt: {p['kind']} · {p['symbol']}\n"
                f"Сторона: {p.get('side', '—')}\nМаржа: {p.get('amount', p.get('margin', '—'))}\n"
                f"SL: {p.get('stop', '—')} · TP: {p.get('target', '—')}\n"
                f"Оценка риска: {p.get('estimated_risk', '—')}\n"
                f"Осталось: {max(0, int((p['expires_ms'] / 1000) - time.time()))} с\n"
                "Подтверждение отправит настоящую операцию."
            )
            self._send(
                text,
                {
                    "inline_keyboard": [
                        [
                            self._button("Подтвердить", "confirm:" + p["id"]),
                            self._button("Отменить", "cancel:" + p["id"]),
                        ]
                    ]
                },
            )

    def _dispatch(self, action, capability=None, capability_alias=None):
        if not self._runtime_valid():
            return
        snapshot = self.api.get_state(0)
        if not self._runtime_valid():
            return
        self._callback_binding = self._binding(snapshot)
        if capability is not None:
            if capability.get("expires_at", 0) <= time.time() or (
                self._mutating(action)
                and (
                    capability.get("binding") != self._callback_binding
                    or capability.get("requires_binding")
                    and self._callback_binding is None
                )
            ):
                self._send(
                    "Кнопка устарела или политика/авторизация изменились. Откройте новое меню."
                )
                return
            if self._mutating(action):
                if self._actions.pop(capability_alias, None) is None:
                    self._send("Эта кнопка уже использована. Откройте новое меню.")
                    return
        b, live = snapshot["bot"], snapshot.get("live", {})
        maximum = snapshot.get("trading_settings", {}).get(
            "active_max_positions", live.get("max_positions", 1)
        )
        policy = snapshot.get("trading_settings", {}).get(
            "active_risk", live.get("risk_policy", {})
        )

        def pct(key, fallback):
            return format(Decimal(str(policy.get(key, fallback))) * 100, "g") + "%"

        if self._wizard_action(action, snapshot):
            return
        if action == "app":
            self._send(
                "Откройте терминал кнопкой ниже. Доступ проверяется по вашему Telegram ID."
                if public_miniapp_url(self._miniapp_url)
                else "Mini App доступен после настройки публичного HTTPS-адреса. "
                "Локальный адрес компьютера в Telegram не работает. "
                "Команды /menu доступны."
            )
        elif action == "trade":
            self._begin_trade()
        elif action == "cancel":
            self._clear_draft()
            self._send("Заполнение заявки отменено.")
        elif action == "autobot":
            mode = (
                "● автоматические сделки Walt <b>включены</b>"
                if live.get("automatic")
                else "○ автоматические сделки Walt <b>выключены</b>"
            )
            self._send_html(
                "<b>◈ Автобот и анализ</b>\n\n"
                f"{mode}\n\n"
                "<b>Анализ без сделок</b> запускает данные и сканер. "
                "Запуск Walt отдельно разрешает автоматические реальные входы и "
                "управление собственными позициями. Стоп сохраняет открытые позиции "
                "и выставленные SL/TP.",
                {
                    "inline_keyboard": [
                        [self._button("Анализ без сделок", "analyze")],
                        [self._button("Запустить автобота Walt", "run")],
                        [
                            self._button("Приостановить входы", "pause"),
                            self._button("Остановить", "stop"),
                        ],
                        [self._button("Риск и лимиты", "risk"), self._button("Paper", "paper")],
                        [self._button("Главное меню", "menu")],
                    ]
                },
            )
        elif action == "analyze":
            self._send(
                self._call_api(
                    "start_analysis",
                )["message"]
            )
        elif action == "account":
            connection, account = live.get("connection", {}), live.get("account", {})
            available = account.get("available")
            linked = "● есть" if connection.get("connected") else "○ не подключён"
            manual = "разрешена" if live.get("enabled") else "выключена"
            balance = self._h(available if available is not None else "—")
            currency = self._h(account.get("currency") or "")
            self._send_html(
                "<b>▣ Счёт агента Walt</b>\n\n"
                f"◍ <b>Подключение:</b> {linked}\n"
                f"✋ <b>Ручная торговля:</b> {manual}\n"
                f"◇ <b>Доступно:</b> <code>{balance}</code> {currency}\n\n"
                "<i>Это отдельный счёт агента, а не весь баланс Telegram-кошелька.</i> "
                "Пополнение — в официальном Walt. "
                "Первую авторизацию завершите на компьютере.",
                {
                    "inline_keyboard": [
                        [{"text": "Пополнить в Walt", "url": "https://t.me/walt"}],
                        [self._button("Подключить Walt", "exchange_connect")],
                        [self._button("Разрешить ручную торговлю", "exchange_enable")],
                        [self._button("Запустить данные Paper", "analyze")],
                        [self._button("Обновить", "account"), self._button("Главное меню", "menu")],
                    ]
                },
            )
        elif action in {"exchange_connect", "exchange_enable"}:
            result = (
                self._call_api(
                    "exchange_connect",
                )
                if action == "exchange_connect"
                else self._call_api(
                    "exchange_enable",
                )
            )
            self._send(result.get("message") or "Проверьте состояние подключения.")
        elif action.startswith(("position-close:", "position-protect:")):
            command, mode, symbol = action.split(":", 2)
            self._begin_position(
                "close" if command == "position-close" else "protect", mode, symbol, snapshot
            )
        elif action in {"start", "menu", "status"}:
            self._send_html(
                self._status(snapshot)
                + "\n\n<b>Запуск Walt</b> разрешает автоматические <b>реальные сделки</b>: "
                f"капитал до <code>{self._h(policy.get('capital_limit', '5'))}</code>, "
                f"риск {self._h(pct('per_trade_pct', '.005'))}, "
                f"плечо 1×, до {maximum} позиций одновременно.\n"
                "<i>Анализ каждую секунду; входы — только по закрытым свечам.</i>"
            )
        elif action in {"run", "resume"}:
            self._ask_autobot_start()
        elif action.startswith("run-confirm:"):
            ident = action.partition(":")[2]
            preview, self._run_preview = self._run_preview, None
            if (
                capability is None
                or not preview
                or preview["id"] != ident
                or preview["expires_ms"] <= int(time.time() * 1000)
                or self._callback_binding is None
                or preview["policy_revision"] != self._callback_binding["revision"]
                or preview["account_binding"] != self._callback_binding["authorization_binding"]
            ):
                self._send("Подтверждение запуска устарело. Запросите /run заново.")
                return
            result = self._call_api("start_autobot", ident)
            self._send(result.get("message") or "Проверьте состояние запуска.")
        elif action == "stop":
            self._send(self.api.stop_autobot()["message"])
        elif action == "pause":
            self._send(self.api.pause_entries(True)["message"])
        elif action == "paper":
            account = b.get("account", {})
            self._send(
                f"Paper · виртуальный счёт\nБаланс: {account.get('cash', '—')}\n"
                f"Позиций: {len(account.get('positions', {}))}\nПрофиль: {b.get('profile', '—')}",
                {
                    "inline_keyboard": [
                        [
                            self._button("Запустить Pro paper", "paper_run"),
                            self._button("Остановить", "paper_stop"),
                        ],
                        [self._button("Главное меню", "menu")],
                    ]
                },
            )
        elif action == "paper_run":
            self._send(self._call_api("start_bot", "pro", False)["message"])
        elif action == "paper_stop":
            self._send(self.api.stop_bot()["message"])
        elif action == "slots" or action.startswith("slots:"):
            value = action.partition(":")[2]
            if not value:
                self._send(
                    f"Лимит: до {maximum} позиций одновременно.\n"
                    "Чтобы изменить: /stop, затем /slots 3 (число от 1 до 10).\n"
                    "Общий риск и минимумы Walt могут запретить дополнительные входы."
                )
            else:
                self._send(self._call_api("save_trading_settings", value)["message"])
        elif action == "risk":
            if callable(getattr(self.api, "risk_profiles", None)):
                self._risk_profiles()
                return
            available = live.get("account", {}).get("available")
            balance = self._h(available if available is not None else "—")
            capital = self._h(policy.get("capital_limit", "5"))
            entries = self._h(policy.get("max_entries_per_day", 3))
            cooldown = self._h(policy.get("cooldown_seconds", 1800))
            self._send_html(
                "<b>⚙ Лимиты реальной торговли</b>\n\n"
                f"◇ <b>Баланс Walt:</b> <code>{balance}</code>\n"
                f"◎ <b>Капитал алгоритма:</b> до <code>{capital}</code>\n"
                f"◈ <b>Риск авто:</b> {self._h(pct('per_trade_pct', '.005'))}\n"
                f"✋ <b>Ручной вход:</b> {self._h(pct('manual_per_trade_pct', '.005'))}\n"
                f"▤ <b>Общий риск:</b> {self._h(pct('total_risk_pct', '.01'))}\n"
                f"▾ <b>Дневной убыток:</b> {self._h(pct('daily_loss_pct', '.02'))}\n"
                f"▾ <b>Просадка:</b> {self._h(pct('max_drawdown_pct', '.05'))}\n"
                f"⚖ <b>Плечо:</b> 1× · <b>Позиций:</b> {maximum}\n"
                f"↻ <b>Входов в сутки:</b> до {entries}\n"
                f"⏳ <b>Пауза между входами:</b> {cooldown} с\n\n"
                "<i>Минимумы Walt и издержки могут запретить вход. "
                "Размер вверх не округляется.</i>\n"
                "/slots N — изменить лимит после остановки."
            )
        elif action.startswith("risk-select:"):
            parts = action.split(":")
            if len(parts) != 3 or not parts[2].isdigit():
                self._send("Кнопка профиля недействительна. Откройте /risk.")
                return
            result = self._call_api("select_risk_profile", parts[1], int(parts[2]))
            self._send(result.get("message") or "Проверьте выбранный профиль риска.")
            if result.get("ok"):
                self._dispatch("risk")
        elif action.startswith("risk-reset-ask:"):
            parts = action.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                self._send(
                    "Сбросить выбранный профиль к стандартным значениям? Торговля не запускается.",
                    {
                        "inline_keyboard": [
                            [
                                self._button(
                                    "Подтвердить сброс профиля",
                                    "risk-reset-confirm:" + ":".join(parts[1:]),
                                )
                            ],
                            [self._button("Отмена", "risk")],
                        ]
                    },
                )
        elif action.startswith("risk-reset-confirm:"):
            parts = action.split(":")
            if len(parts) != 3 or not parts[2].isdigit():
                self._send("Подтверждение сброса устарело. Откройте /risk.")
                return
            result = self._call_api("reset_risk_profile", parts[1], int(parts[2]))
            self._send(result.get("message") or "Проверьте параметры профиля.")
            if result.get("ok"):
                self._dispatch("risk")
        elif action == "positions":
            self._dispatch_positions(live)
        elif action == "paper_positions":
            self._dispatch_paper_positions(b)
        elif action.startswith("orders:"):
            self._dispatch_orders(action, snapshot)
        elif action == "pending":
            self._pending(live)
        elif action.startswith(("confirm:", "cancel:", "close:")):
            command, value = action.split(":", 1)
            result = self._call_api(
                "live_action", command, {"symbol": value} if command == "close" else {"id": value}
            )
            self._send(
                result.get("message")
                or result.get("result", {}).get("message")
                or ("Предпросмотр подготовлен" if result.get("ok") else "Операция не выполнена")
            )
            if command == "close" and result.get("ok"):
                self._pending(self.api.get_state(0)["live"])
        elif action.startswith(("markets:", "market:")):
            self._dispatch_market(action, snapshot, b)
        elif action == "history":
            self._dispatch_history(live)
        else:
            self._send_html(
                "<b>◆ Breakout Desk · команды</b>\n\n"
                "<b>Основное</b>\n"
                "/menu — меню · /app — терминал Mini App\n"
                "/status — состояние · /positions — позиции Walt\n\n"
                "<b>Торговля</b>\n"
                "/trade — ручная заявка · /cancel — отмена заполнения\n"
                "/run — автобот Walt · /pause — пауза входов · /stop — стоп\n"
                "/pending — подтверждения · /history — история\n\n"
                "<b>Анализ и риск</b>\n"
                "/analyze — данные без сделок · /markets — рынки\n"
                "/market BTC — анализ · /risk — лимиты\n"
                "/slots N — лимит позиций (1–10)\n\n"
                "<i>Первое подключение Walt выполняется на компьютере. "
                "Пульт работает, пока приложение или headless-служба запущены.</i>"
            )

    def _dispatch_positions(self, live):
        rows = live.get("account", {}).get("positions", [])
        if not rows:
            self._send("Открытых позиций Walt нет либо счёт ещё не подключён.")
        for p in rows:
            symbol = p["contract_base_asset"]
            self._send(
                f"Walt · {symbol} {str(p['side']).upper()} {p['leverage']}×\n"
                f"Размер: {p['value_base']} · маржа: {p['margin_quote']}\n"
                f"Вход: {p['avg_entry_price']}\nЛиквидация: {p['liquidation_price']}\n"
                f"Funding уплачен: {p.get('funding_paid_quote', '—')}",
                {
                    "inline_keyboard": [
                        [
                            self._button("Закрыть", "position-close:walt:" + symbol),
                            self._button("Изменить SL/TP", "position-protect:walt:" + symbol),
                        ],
                        [
                            self._button("Заявки", "orders:" + symbol),
                            self._button("Обновить", "positions"),
                        ],
                        [
                            self._button("Paper-позиции", "paper_positions"),
                            self._button("Меню", "menu"),
                        ],
                    ]
                },
            )
        if not rows:
            self._send(
                "Для виртуальных позиций выберите Paper.",
                {
                    "inline_keyboard": [
                        [
                            self._button("Paper-позиции", "paper_positions"),
                            self._button("Новая сделка", "trade"),
                        ]
                    ]
                },
            )

    def _dispatch_paper_positions(self, b):
        rows = b.get("account", {}).get("positions", {})
        if not rows:
            self._send("Открытых виртуальных позиций нет.")
        for symbol, position in rows.items():
            self._send(
                f"Paper · {symbol} {str(position.get('side', '')).upper()}\n"
                f"Количество: {position.get('quantity', '—')}\n"
                f"Вход: {position.get('entry', '—')}\n"
                f"SL: {position.get('stop', '—')} · TP: {position.get('target', '—')}",
                {
                    "inline_keyboard": [
                        [
                            self._button("Закрыть Paper", "position-close:paper:" + symbol),
                            self._button("Изменить SL/TP", "position-protect:paper:" + symbol),
                        ],
                        [
                            self._button("Позиции Walt", "positions"),
                            self._button("Меню", "menu"),
                        ],
                    ]
                },
            )

    def _dispatch_orders(self, action, snapshot):
        symbol = action.partition(":")[2]
        if symbol not in self._catalog(snapshot):
            self._send("Инструмент не найден.")
            return
        result = self.api.exchange_orders(symbol)
        rows = result.get("orders", [])[:10]
        self._send(
            f"Заявки Walt · {symbol}\n"
            + (
                "\n".join(
                    f"{r.get('id', '—')} · {r.get('side', '—')} · {r.get('status', '—')}"
                    for r in rows
                )
                if result.get("ok") and rows
                else result.get("message") or "Заявок нет."
            )
        )

    def _dispatch_market(self, action, snapshot, b):
        if action.startswith("markets:"):
            page = max(0, min(20, int(action.split(":")[1])))
            market = snapshot["market"]
            rows = sorted(market.get("catalog", []), key=lambda r: r["symbol"])
            buttons = [
                [self._button(r["symbol"], "market:" + r["symbol"]) for r in rows[i : i + 2]]
                for i in range(page * 10, min(page * 10 + 10, len(rows)), 2)
            ]
            buttons.append(
                [
                    self._button("Назад", "markets:" + str(max(0, page - 1))),
                    self._button("Меню", "menu"),
                    self._button(
                        "Далее", "markets:" + str(max(0, min((len(rows) - 1) // 10, page + 1)))
                    ),
                ]
            )
            self._send(
                f"Рынки · {page + 1}/{max(1, (len(rows) + 9) // 10)} · всего {len(rows)}",
                {"inline_keyboard": buttons},
            )
            return
        symbol = action.split(":", 1)[1].upper()
        ticker = snapshot["market"].get("tickers", {}).get(symbol)
        if not ticker:
            self._send("Инструмент не найден")
            return
        analysis = b.get("health", {}).get("analysis", {}).get("symbols", {}).get(symbol, {})
        self._send(
            f"{symbol}\nЦена: {ticker.get('price') or 'нет источника'}\n"
            f"24 ч: {ticker.get('change24h') if ticker.get('change24h') is not None else '—'}%\n"
            f"Условия: {analysis.get('score') if analysis.get('score') is not None else '—'}/100 · "
            f"{analysis.get('side') or '—'}\n"
            f"RSI: {analysis.get('rsi') or '—'} · RVOL: {analysis.get('relative_volume') or '—'}\n"
            f"Поддержка: {analysis.get('support') or '—'}\n"
            f"Сопротивление: {analysis.get('resistance') or '—'}\n"
            "Оценка — выполнение правил, не вероятность прибыли.",
            {
                "inline_keyboard": [
                    [self._button("Открыть ручную заявку", "trade")],
                    [self._button("Рынки", "markets:0")],
                ]
            },
        )

    def _dispatch_history(self, live):
        rows = live.get("history", [])[:8]
        self._send(
            "Последние операции Walt\n"
            + (
                "\n".join(
                    f"{r.get('symbol', '—')} · {r.get('kind', '—')} · {r['state']}" for r in rows
                )
                or "Операций ещё нет"
            )
        )

    def _inspect_update(self, update):
        """Authenticate locally, before any queue admission or urgent side effect."""
        if not isinstance(update, dict):
            return False
        callback = update.get("callback_query")
        message = (
            callback.get("message", {}) if isinstance(callback, dict) else update.get("message", {})
        )
        if not isinstance(message, dict):
            return False
        actor = callback.get("from", {}) if isinstance(callback, dict) else message.get("from", {})
        chat = message.get("chat", {})
        if not isinstance(actor, dict) or not isinstance(chat, dict):
            return False
        if (
            chat.get("type") != "private"
            or chat.get("id") != self._owner
            or actor.get("id") != self._owner
            or actor.get("is_bot")
            or message.get("forward_origin")
        ):
            return False
        text = ""
        capability, capability_alias = None, None
        if callback:
            prefix = f"d:{self._session}:"
            data = callback.get("data", "")
            if (
                not isinstance(data, str)
                or not data.startswith(prefix)
                or len(data.encode("utf-8")) > 64
            ):
                return False
            capability_alias = data[len(prefix) :]
            capability = self._actions.get(capability_alias)
            if not isinstance(capability, dict) or capability.get("expires_at", 0) <= time.time():
                return False
            action = capability.get("action")
            if not isinstance(action, str):
                return False
        else:
            stamp = message.get("date")
            if (
                type(stamp) is not int
                or stamp < self._started_at
                or not 0 <= time.time() - stamp <= 120
            ):
                return False
            text = str(message.get("text", ""))
            command, _, argument = text.partition(" ")
            action = command.split("@", 1)[0].lstrip("/").lower()
            if action == "market":
                action = "market:" + argument.strip().upper()
            elif action == "slots":
                action = "slots:" + argument.strip()
            elif action == "markets":
                action = "markets:0"
            elif not text.startswith("/"):
                action = "help"
        return {
            "action": action,
            "text": text,
            "callback": callback,
            "capability": capability,
            "capability_alias": capability_alias,
        }

    def handle_update(self, update, *, callback_acknowledged=False):
        inspected = self._inspect_update(update)
        if not inspected or not self._runtime_valid():
            return False
        action, text, callback = (inspected["action"], inspected["text"], inspected["callback"])
        if callback and not callback_acknowledged:
            self._request("answerCallbackQuery", {"callback_query_id": callback["id"]})
        if not self._runtime_valid():
            return False
        with self._draft_lock:
            if not self._runtime_valid():
                return False
            if text and not text.startswith("/") and self._wizard_text(text):
                return True
            if not action.startswith("w:"):
                self._clear_draft()  # Navigation/commands never leave a hidden confirmable draft.
            self._dispatch(action, inspected["capability"], inspected["capability_alias"])
        return True

    def _runtime_valid(self):
        context = getattr(self._dispatch_context, "current", None)
        return context is None or (not context[1].is_set() and context[0] == self._dispatch_epoch)

    def _call_api(self, method, *args):
        if not self._runtime_valid():
            raise RuntimeError("Команда отменена остановкой")
        return getattr(self.api, method)(*args)

    @staticmethod
    def _drain(inbox):
        while True:
            try:
                inbox.get_nowait()
                inbox.task_done()
            except queue.Empty:
                return

    def _start_dispatcher(self):
        with self._dispatch_lock:
            if any(thread.is_alive() for thread in self._dispatch_threads):
                return False
            self._dispatch_epoch += 1
            stopped = self._dispatch_stop = threading.Event()
            inbox = self._inbox = queue.Queue(maxsize=16)
            urgent = self._urgent = queue.Queue(maxsize=1)
            self._urgent_done.set()
            self._received.clear()
            self._received_order.clear()

            def normal_worker():
                try:
                    while not stopped.is_set():
                        try:
                            epoch, update = inbox.get(timeout=0.1)
                            source = inbox
                        except queue.Empty:
                            try:
                                event = self._notifications.get_nowait()
                            except queue.Empty:
                                continue
                            epoch, update, source = (
                                self._dispatch_epoch,
                                {"notification": event},
                                self._notifications,
                            )
                        try:
                            while not stopped.is_set() and not self._urgent_done.wait(0.1):
                                pass
                            self._dispatch_context.current = (epoch, stopped)
                            if self._runtime_valid():
                                if source is self._notifications:
                                    self._send(self._notification_text(update["notification"]))
                                else:
                                    self.handle_update(update, callback_acknowledged=True)
                        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                            if self._runtime_valid():
                                with self._state_lock:
                                    self._state["message"] = (
                                        "Команда не завершена. Проверьте состояние счёта."
                                    )
                        finally:
                            self._dispatch_context.current = None
                            source.task_done()
                finally:
                    if self._draft_lock.acquire(blocking=False):
                        try:
                            self._clear_draft()
                        finally:
                            self._draft_lock.release()

            def urgent_worker():
                while not stopped.is_set():
                    try:
                        epoch, inspected = urgent.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    try:
                        self._dispatch_context.current = (epoch, stopped)
                        if not self._runtime_valid():
                            continue
                        action = inspected["action"]
                        # Root publishes disable/Controller.stop before its slower cleanup.
                        if action == "pause":
                            result = self.api.pause_entries(True)
                        elif action == "paper_stop":
                            result = self.api.stop_bot()
                        else:
                            result = self.api.stop_autobot()
                        self._clear_draft()
                        if self._runtime_valid():
                            callback = inspected["callback"]
                            if callback:
                                try:
                                    self._request(
                                        "answerCallbackQuery",
                                        {
                                            "callback_query_id": callback["id"],
                                        },
                                        timeout=2,
                                    )
                                except (OSError, ValueError, RuntimeError):
                                    pass
                            self._send(result.get("message") or "Новые операции остановлены.")
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                        with self._state_lock:
                            self._state["message"] = "Проверьте остановку в приложении."
                    finally:
                        if epoch == self._dispatch_epoch:
                            self._urgent_done.set()
                        self._dispatch_context.current = None
                        urgent.task_done()

            self._dispatch_threads = (
                threading.Thread(target=normal_worker, name="telegram-commands", daemon=True),
                threading.Thread(target=urgent_worker, name="telegram-urgent-stop", daemon=True),
            )
            for thread in self._dispatch_threads:
                thread.start()
        return True

    def _enqueue_update(self, update):
        """Bounded runtime admission; direct handle_update remains synchronous."""
        inspected = self._inspect_update(update)
        update_id = update.get("update_id") if isinstance(update, dict) else None
        if not inspected or type(update_id) is not int:
            return False
        with self._dispatch_lock:
            inspected = self._inspect_update(update)
            if (
                not inspected
                or self._dispatch_stop.is_set()
                or update_id in self._received
                or not any(thread.is_alive() for thread in self._dispatch_threads)
            ):
                return False
            if len(self._received_order) == self._received_order.maxlen:
                self._received.discard(self._received_order[0])
            self._received_order.append(update_id)
            self._received.add(update_id)
            urgent = inspected["action"] in {"stop", "pause", "paper_stop"}
            if urgent:
                self._dispatch_epoch += 1
                self._session = secrets.token_hex(4)
                self._actions.clear()
                self._run_preview = None
                self._urgent_done.clear()
                self._drain(self._inbox)
                self._drain(self._urgent)  # Coalesce pending stop requests; one worker only.
                self._urgent.put_nowait((self._dispatch_epoch, inspected))
                return True
            epoch = self._dispatch_epoch
        callback = inspected["callback"]
        if callback:
            try:
                self._request(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback["id"],
                    },
                    timeout=2,
                )
            except (OSError, ValueError, RuntimeError):
                return False
        with self._dispatch_lock:
            if self._dispatch_stop.is_set() or epoch != self._dispatch_epoch:
                return False
            try:
                self._inbox.put_nowait((epoch, copy.deepcopy(update)))
            except queue.Full:
                with self._state_lock:
                    self._state["message"] = "Очередь команд занята. Дождитесь завершения запроса."
                return False
        return True

    def _stop_dispatcher(self):
        with self._dispatch_lock:
            self._dispatch_epoch += 1
            self._dispatch_stop.set()
            self._session = secrets.token_hex(4)
            self._actions.clear()
            self._run_preview = None
            self._drain(self._inbox)
            self._drain(self._urgent)
            self._drain(self._notifications)
            self._urgent_done.set()
        # Closing Telegram must not wait for an in-flight venue call to release its draft.
        if self._draft_lock.acquire(blocking=False):
            try:
                self._clear_draft()
            finally:
                self._draft_lock.release()

    def notify(self, event):
        if event.get("type") == "price_alert" and event.get("notify_telegram") is not True:
            return
        if self.snapshot()["running"] and event.get("type") in {
            "live_submitted",
            "live_halt",
            "live_signal_skipped",
            "live_exit_queued",
            "paper_open",
            "paper_close",
            "risk_halt",
            "price_alert",
        }:
            try:
                self._notifications.put_nowait(dict(event))
            except queue.Full:
                pass

    @staticmethod
    def _notification_text(event):
        kind = event.get("type")
        if kind == "price_alert":
            return (
                "Ценовое оповещение · "
                + str(event.get("symbol", ""))
                + "\n"
                + str(event.get("message", "Условие выполнено"))
                + "\nИсточник: публичные данные Hyperliquid. Торговая заявка не создаётся."
            )
        if kind in {"paper_open", "paper_close"}:
            text = (
                "Paper · "
                + str(event.get("symbol", ""))
                + "\n"
                + ("Позиция открыта" if kind == "paper_open" else "Позиция закрыта")
                + f"\nСторона: {str(event.get('side', '—')).upper()}"
                + f"\nКоличество: {event.get('quantity', '—')}"
                + f"\nВход: {event.get('entry', '—')}"
            )
            if kind == "paper_close":
                return (
                    text
                    + f"\nВыход: {event.get('exit', '—')}"
                    + f"\nЧистый результат: {event.get('net_pnl', event.get('pnl', '—'))}"
                )
            return text + f"\nSL: {event.get('stop', '—')} · TP: {event.get('target', '—')}"
        if kind in {"live_signal_skipped", "live_exit_queued"}:
            return (
                ("Walt · сигнал пропущен" if kind == "live_signal_skipped" else "Walt · выход")
                + f"\nИнструмент: {event.get('symbol', '—')}"
                + f"\nПричина: {event.get('reason', '—')}"
            )
        return (
            ("Сканер" if kind == "risk_halt" else "Walt")
            + " · "
            + str(event.get("symbol", ""))
            + "\n"
            + (
                "Запрос отправлен. Результат сверяется с Walt."
                if kind == "live_submitted"
                else str(event.get("reason", "Автобот остановлен"))
            )
        )

    def _run(self):
        lock = None
        stage = "lock"
        try:
            self._stage(stage)
            lock = ProcessLock(self.path.with_suffix(".lock"))
            self._stage(stage := "getMe")
            me = self._request("getMe", {})
            if not isinstance(me, dict):
                raise ValueError("Invalid bot response")
            self._stage(stage := "getWebhookInfo")
            webhook = self._request("getWebhookInfo", {})
            if not isinstance(webhook, dict):
                raise ValueError("Invalid webhook response")
            if webhook.get("url"):
                self._failure("webhook_present")
                return
            self._stage(stage := "setMyCommands")
            self._request(
                "setMyCommands",
                {
                    "scope": {"type": "chat", "chat_id": self._owner},
                    "commands": [
                        {"command": "menu", "description": "Панель управления"},
                        {"command": "app", "description": "Открыть терминал Mini App"},
                        {"command": "trade", "description": "Ручная рыночная заявка"},
                        {"command": "cancel", "description": "Отменить заполнение заявки"},
                        {"command": "analyze", "description": "Анализ без автоматических сделок"},
                        {"command": "status", "description": "Состояние сканера и Walt"},
                        {"command": "run", "description": "Запустить реального автобота Walt"},
                        {"command": "stop", "description": "Остановить новые сделки"},
                        {"command": "positions", "description": "Позиции Walt"},
                        {"command": "markets", "description": "Рынки"},
                        {"command": "risk", "description": "Ограничения риска"},
                        {"command": "slots", "description": "Лимит одновременных позиций"},
                    ],
                },
            )
            if url := public_miniapp_url(self._miniapp_url):
                try:
                    self._stage("setChatMenuButton")
                    self._request(
                        "setChatMenuButton",
                        {
                            "chat_id": self._owner,
                            "menu_button": {
                                "type": "web_app",
                                "text": "Терминал",
                                "web_app": {"url": url},
                            },
                        },
                    )
                except (OSError, RuntimeError, ValueError):
                    self._revoke_miniapp()
            self._stage(stage := "sendMessage")
            self._send_html(
                "<b>◆ Breakout Desk · пульт готов</b>\n\n"
                "● Запуск Walt разрешает автоматические <b>реальные сделки</b> "
                "с заданными лимитами.\n\n"
                "<i>/menu — состояние и управление</i>"
            )
            self._stage(stage := "dispatcher")
            if not self._start_dispatcher():
                raise RuntimeError("Предыдущая команда ещё завершается")
            with self._state_lock:
                self._state.update(
                    running=True,
                    status="running",
                    username=me.get("username", ""),
                    message="Пульт работает. Откройте /menu в боте.",
                )
            while not self._stop.is_set():
                try:
                    self._stage(stage := "getUpdates")
                    updates = self._request(
                        "getUpdates",
                        {
                            "offset": self._offset,
                            "timeout": 10,
                            "allowed_updates": ["message", "callback_query"],
                            "limit": 30,
                        },
                        timeout=17,
                    )
                    if not isinstance(updates, list):
                        raise ValueError("Invalid updates response")
                    with self._state_lock:
                        self._state.update(
                            status="running",
                            error_code=None,
                            error_class=None,
                            telegram_error_code=None,
                            message="Пульт работает. Откройте /menu в боте.",
                        )
                    for update in updates:
                        self._offset = max(self._offset, int(update["update_id"]) + 1)
                        with self._state_lock:
                            self._save()  # Receipt before effects: at-most-once dispatch.
                        if not self._stop.is_set():
                            self._enqueue_update(update)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                    if not self._stop.is_set():
                        self._failure("getUpdates", exc, fatal=False)
                        self._stop.wait(3)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            self._failure(stage, exc)
        finally:
            self._stop_dispatcher()
            self._revoke_miniapp()
            if lock:
                lock.close()
            with self._state_lock:
                self._state["running"] = False
                if self._state["status"] != "error":
                    self._state.update(status="stopped", stage="stopped")
            self._token = ""

    def shutdown(self):
        self._stop.set()
        self._stop_dispatcher()
        self._revoke_miniapp()
