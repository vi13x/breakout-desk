"""Native terminal: public charts, paper strategy, explicit opt-in Walt execution."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
import webbrowser
from dataclasses import replace

from .decision_cards import paper_card_id, signal_key_from_fields, walt_card_id
from .desktop_core import DesktopController
from .exchange_service import WALT_URL, ExchangeService
from .executor_state import ExecutorState, policy_fingerprint
from .live_execution import LiveBlocked, LiveExecution
from .manual_execution import ManualExecution
from .market_service import MarketService
from .models import jsonable
from .research_services import ResearchServices
from .telegram_control import TelegramControl
from .trading_settings import PolicyError, TradingSettingsStore
from .wallet_settings import WalletSettingsStore
from .walt_mcp import WaltMcpService
from .workbench import Workbench

REFERENCES = {
    "murphy": "https://www.penguinrandomhouse.com/books/350647/technical-analysis-of-the-financial-markets-by-john-j-murphy/",
    "grimes": "https://www.wiley.com/en-us/the-art-and-science-of-technical-analysis-market-structure-price-action-and-trading-strategies-p-9781118115121",
    "chan": "https://onlinelibrary.wiley.com/doi/book/10.1002/9781118676998",
}


class TerminalApi:
    def __init__(self, controller=None, market=None, wallet=None, walt=None, live=None):
        self._controller = controller or DesktopController()
        self._trading_preferences = TradingSettingsStore(
            self._controller.data_dir / "trading-preferences.json"
        )
        self._market = market or MarketService()
        self._wallet = wallet or WalletSettingsStore(
            self._controller.data_dir / "wallet-settings.json"
        )
        self._walt = walt or WaltMcpService(self._controller.data_dir)
        self._executor_state = ExecutorState(self._controller.data_dir / "executor-policy.json")
        self._start_approvals = {}
        self._transfer_approvals = {}
        self._resume_attempted = False
        self._active_grant = None
        try:
            initial_config = self._controller._config("guarded")
        except PolicyError:
            initial_config = self._monitoring_config("guarded")
        self._live = live or LiveExecution(self._walt, self._controller.data_dir, initial_config)
        if hasattr(self._live, "set_policy_validator"):
            self._live.set_policy_validator(self._entry_policy)
        self._manual = ManualExecution(self._controller, self._live)
        self._exchange = ExchangeService(self._controller, self._live)
        if hasattr(self._controller, "add_event_listener"):
            self._controller.add_event_listener(self._live.on_signal)
            self._controller.add_event_listener(self._scanner_event)
            self._controller.add_event_listener(self._manual.offer_event)
        self._autobot_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._autobot_cancel = threading.Event()
        self._autobot_state = {"status": "stopped", "message": "Автобот выключен"}
        self._remote = TelegramControl(self, self._controller.data_dir)
        if hasattr(self._controller, "add_event_listener"):
            self._controller.add_event_listener(self._remote.notify)
        self._live._emit = self._on_live_event
        self._window = None
        self._closed = False
        self._ledger_cache = []
        self._ledger_at = 0.0
        self._ledger_profile = None
        self._session_token = ""
        try:
            self._workbench = Workbench(
                self._controller,
                self._market,
                self._live,
                emit=self._controller._event if hasattr(self._controller, "_event") else None,
            )
        except PolicyError:
            from .service_unavailable import ServiceUnavailable

            self._workbench = ServiceUnavailable("Восстановите настройки риска для исследований")
        self._research_services = ResearchServices(self._controller, self._market, self._live)

    def _monitoring_config(self, profile):
        from .config import load_config
        from .desktop_core import PROFILE_FILES

        cfg = load_config(self._controller.project_root / "config" / PROFILE_FILES[profile])
        return replace(
            cfg,
            external=replace(cfg.external, block_new_entries=True),
            state_path=self._controller.data_dir / f"{profile}.sqlite3",
        )

    def _grant_binding(self):
        value = self._walt.snapshot().get("authorization_binding")
        return value if isinstance(value, str) and 16 <= len(value) <= 256 else None

    def _entry_policy(self):
        policy = self._trading_preferences.get()
        state = self._executor_state.raw()
        if state["role"] != "executor":
            raise ValueError("Это устройство не является активным исполнителем")
        if self._active_grant and self._grant_binding() != self._active_grant:
            raise ValueError("Авторизация счёта изменилась. Нужна новая сверка и запуск")
        actual = jsonable(self._live.config.risk)
        if any(str(actual.get(name)) != str(value) for name, value in policy["risk"].items()):
            # Decimal formatting (0.005 versus .005) is normalized before comparison.
            from .models import dec

            if any(dec(actual.get(name)) != dec(value) for name, value in policy["risk"].items()):
                raise ValueError(
                    "Действующая политика риска изменилась; остановите и запустите заново"
                )
        return {
            "revision": policy["revision"],
            "profile_id": policy["profile_id"],
            "fingerprint": policy_fingerprint(self._approval_policy()),
        }

    def _approval_policy(self):
        from . import __version__

        policy = self._trading_preferences.get()
        cfg = self._controller._config("pro")
        return {
            **policy,
            "strategy_parameters": jsonable(cfg.strategy),
            "advanced_parameters": jsonable(cfg.advanced),
            "algorithm_version": __version__,
        }

    def _configure_live_policy(self):
        grant = self._grant_binding()
        if grant is None:
            raise ValueError("Не удалось проверить привязку авторизации Walt")
        self._active_grant = grant
        self._live.config = self._controller._config("guarded")
        self._live.set_policy_context(self._entry_policy())

    def _secure_resume(self):
        storage = self._walt.snapshot().get("secret_storage", {})
        return isinstance(storage, dict) and storage.get("auto_resume_available") is True

    def _revoke_resume(self, message):
        self._start_approvals.clear()
        self._executor_state.invalidate(message)

    def executor_settings(self):
        return {
            "ok": True,
            "result": self._executor_state.snapshot(secure_available=self._secure_resume()),
        }

    def save_executor_settings(self, values, revision):
        def save():
            if self._live.snapshot().get("enabled") or self._controller.get_snapshot().get(
                "running"
            ):
                raise ValueError("Сначала остановите алгоритм")
            self._executor_state.configure(values, revision)
            self._start_approvals.clear()
            return self._executor_state.snapshot(secure_available=self._secure_resume())

        return self._research_call(save)

    def onboarding_state(self):
        connection, live = self._walt.snapshot(), self._live.snapshot()
        policy = self.trading_settings()
        account = live.get("account", {})
        stamp = account.get("updated_ms")
        age = time.time_ns() // 1_000_000 - stamp if type(stamp) is int else None
        # Connection progress/errors must remain visible while the trading
        # service still has an older generic account message.
        if connection.get("connected") is True and connection.get("status") == "connected":
            message = live.get("message") or connection.get("message")
        else:
            message = connection.get("message") or live.get("message")
        return {
            "ok": True,
            "result": {
                "connected": connection.get("connected") is True,
                "trading_scope": connection.get("trading_scope") is True,
                "account_ready": age is not None and 0 <= age <= 5000,
                "available": account.get("available"),
                "currency": account.get("currency"),
                "account_age_ms": age,
                "policy_error": policy.get("policy_error"),
                "secure_storage": connection.get("secret_storage", {}),
                "resume_available": self._secure_resume(),
                "running": live.get("automatic") is True,
                "setup_status": live.get("account_sync", {}).get("status", "waiting"),
                "connection_status": connection.get("status"),
                "message": message,
            },
        }

    def risk_profiles(self):
        return self._research_call(self.trading_settings)

    def _edit_risk(self, method, *args):
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Дождитесь завершения запуска"}
        try:
            with self._lifecycle_lock:
                if self._controller.get_snapshot().get("running") or self._live.snapshot().get(
                    "enabled"
                ):
                    raise ValueError(
                        "Сначала остановите алгоритм; открытые позиции сохранят свои правила"
                    )
                getattr(self._trading_preferences, method)(*args)
                self._active_grant = None
                self._executor_state.invalidate(
                    "Настройки риска изменены; нужен новый явный запуск"
                )
                self._start_approvals.clear()
                self._live.config = self._controller._config("guarded")
                if hasattr(self._live, "set_policy_context"):
                    self._live.set_policy_context(self._entry_policy())
                self._clear_previews()
                return {
                    "ok": True,
                    "result": self.trading_settings(),
                    "message": "Настройки сохранены. Запуск выполняется отдельно.",
                }
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except (OSError, RuntimeError, sqlite3.Error):
            return {"ok": False, "message": "Не удалось сохранить настройки риска"}
        finally:
            self._autobot_lock.release()

    def select_risk_profile(self, profile_id, revision):
        return self._edit_risk("select_profile", profile_id, revision)

    def save_risk_profile(self, profile_id, patch, revision):
        return self._edit_risk("save_profile", profile_id, patch, revision)

    def reset_risk_profile(self, profile_id, revision):
        return self._edit_risk("reset_profile", profile_id, revision)

    def recover_risk_defaults(self, fingerprint):
        return self._edit_risk("recover_defaults", fingerprint)

    def recover_walt_operations(self):
        return self._research_call(self._live.reconcile_uncertain)

    def refresh_walt_account(self):
        return self._research_call(self._live.refresh)

    def _transfer_check(self):
        if self._controller.get_snapshot().get("running") or self._live.snapshot().get("enabled"):
            raise ValueError("Сначала остановите алгоритм")
        if self._grant_binding() is None:
            raise ValueError("Не проверена прежняя авторизация Walt")
        live = self._live.refresh()
        if (
            live.get("account", {}).get("positions")
            or live.get("pending")
            or live.get("uncertain")
            or self._live.recovery_snapshot().get("remaining")
        ):
            raise ValueError("Передача доступна только без позиций и незавершённых операций")
        catalog = self._live._read("perps_list_contracts")
        if (
            not isinstance(catalog, dict)
            or not isinstance(catalog.get("contracts"), list)
            or any(catalog.get(key) for key in ("nextCursor", "next_cursor", "hasMore", "has_more"))
        ):
            raise ValueError("Не удалось полностью проверить каталог Walt")
        contracts = catalog["contracts"]
        if not contracts or len(contracts) > 500:
            raise ValueError("Не удалось полностью проверить каталог Walt")
        deadline = time.monotonic() + 120
        for contract in contracts:
            if time.monotonic() > deadline:
                raise ValueError("Полная сверка заявок не завершена; передача запрещена")
            result = self._live._read(
                "perps_list_orders",
                {
                    "contractId": contract["contract_id"],
                    "limit": 100,
                    "statuses": ["pending", "processing", "processed", "partially_filled"],
                },
            )
            if not isinstance(result, dict) or not isinstance(result.get("orders"), list):
                raise ValueError("Не удалось проверить все заявки Walt")
            if result["orders"] or result.get("nextCursor") or result.get("next_cursor"):
                raise ValueError("Есть незавершённые заявки; передача запрещена")
        live = self._live.refresh()
        if (
            live.get("account", {}).get("positions")
            or live.get("pending")
            or live.get("uncertain")
            or self._live.recovery_snapshot().get("remaining")
        ):
            raise ValueError("Состояние счёта изменилось во время сверки")
        return {
            "grant": self._grant_binding(),
            "policy": policy_fingerprint(self._approval_policy()),
            "revision": self._executor_state.raw()["revision"],
        }

    def prepare_executor_transfer(self):
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Дождитесь завершения запуска"}
        try:
            checks = self._transfer_check()
            ident = secrets.token_hex(16)
            self._transfer_approvals.clear()
            self._transfer_approvals[ident] = {
                **checks,
                "expires_ms": time.time_ns() // 1_000_000 + 120000,
            }
            return {
                "ok": True,
                "preview": {
                    "id": ident,
                    "message": (
                        "Этот исполнитель будет отключён. "
                        "Авторизацию на другом устройстве нужно настроить отдельно."
                    ),
                },
            }
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else "Не удалось проверить возможность передачи",
            }
        finally:
            self._autobot_lock.release()

    def complete_executor_transfer(self, preview_id):
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Дождитесь завершения запуска"}
        try:
            preview = (
                self._transfer_approvals.pop(preview_id, None)
                if isinstance(preview_id, str)
                else None
            )
            if not preview or preview["expires_ms"] <= time.time_ns() // 1_000_000:
                raise ValueError("Предпросмотр передачи истёк; повторите сверку")
            checks = self._transfer_check()
            if any(checks[key] != preview[key] for key in checks):
                raise ValueError("Условия передачи изменились; повторите сверку")
            self._live.disable()
            self._controller.stop()
            self._executor_state.retire()
            self._start_approvals.clear()
            self._active_grant = None
            self._walt.disconnect()
            return {
                "ok": True,
                "message": (
                    "Этот исполнитель отключён. "
                    "Новый исполнитель требует отдельного подключения и запуска владельцем."
                ),
            }
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
            return {
                "ok": False,
                "message": str(exc) if isinstance(exc, ValueError) else "Передача не завершена",
            }
        finally:
            self._autobot_lock.release()

    def _controller_devices(self):
        server = getattr(self, "_public_server", None)
        devices = getattr(getattr(server, "application", None), "controllers", None)
        if devices is None or server.ssl_context is None:
            raise ValueError("Сопряжение доступно на исполнителе с включённым HTTPS")
        return server, devices

    def create_controller_pairing(self):
        def create():
            server, devices = self._controller_devices()
            return {
                "origin": server.origin,
                "fingerprint": getattr(server, "fingerprint", None),
                **devices.create_code(),
            }

        return self._research_call(create)

    def paired_controllers(self):
        return self._research_call(lambda: self._controller_devices()[1].list())

    def revoke_controller(self, ident):
        return self._research_call(lambda: self._controller_devices()[1].revoke(ident))

    def migration_status(self, source=None):
        return self._research_call(lambda: self._controller.migration_status(source))

    def migrate_legacy(self, source):
        return {
            "ok": False,
            "message": (
                "Перенос выполняется до запуска приложения: закройте старую версию "
                "и запустите с --migrate-from."
            ),
        }

    def autobot_preview(self):
        try:
            policy = self._approval_policy()
            if self._executor_state.raw()["role"] != "executor":
                raise ValueError("Это устройство не является исполнителем")
            connection, live = self._walt.snapshot(), self._live.snapshot()
            if not connection.get("connected") or not connection.get("trading_scope"):
                raise ValueError("Сначала подключите Walt с торговым разрешением")
            if self._grant_binding() is None:
                raise ValueError(
                    "Не удалось проверить привязку авторизации Walt; переподключите счёт"
                )
            if live.get("uncertain"):
                raise ValueError("Сначала выполните сверку неопределённых операций")
            stamp = live.get("account", {}).get("updated_ms")
            if type(stamp) is not int or not 0 <= time.time_ns() // 1_000_000 - stamp <= 5000:
                self._live.start_monitor()
                raise ValueError("Данные счёта Walt устарели; дождитесь успешного обновления")
            ident = secrets.token_hex(16)
            preview = {
                "id": ident,
                "expires_ms": time.time_ns() // 1_000_000 + 120000,
                "policy_revision": policy["revision"],
                "policy": policy,
                "account_binding": self._grant_binding(),
                "auto_resume": self._executor_state.raw()["auto_resume"],
            }
            self._start_approvals.clear()
            self._start_approvals[ident] = preview
            return {"ok": True, "preview": preview}
        except (ValueError, RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else "Не удалось проверить условия запуска",
            }

    def bootstrap(self):
        settings = self._controller.load_settings()
        public = {key: value for key, value in settings.items() if key != "token"}
        public["token_saved"] = bool(settings.get("token"))
        public["secret_storage"] = bool(getattr(self._controller, "supports_secret_storage", False))
        try:
            cfg = self._controller._config(settings.get("profile", "guarded"))
        except PolicyError:
            cfg = self._monitoring_config(settings.get("profile", "guarded"))
        return {
            "settings": public,
            "wallet": self._wallet.snapshot(),
            "state": self.get_state(0),
            "trading_settings": self.trading_settings(),
            "strategies": self.get_strategies()["items"],
            "capabilities": {
                "mode": "walt",
                "live_execution": self._live.snapshot()["enabled"],
                "live_supported": True,
                "charts": "TradingView Lightweight Charts 5.3.0",
                "source": "Hyperliquid",
            },
            "actual_config": {
                "strategy": jsonable(cfg.strategy),
                "risk": jsonable(cfg.risk),
                "advanced": jsonable(getattr(cfg, "advanced", None)),
            },
        }

    def get_state(self, after=0):
        snapshot = self._controller.get_snapshot()
        live = self._live.snapshot()
        market = self._market.snapshot()
        profile = snapshot.get("profile", "guarded")
        if time.monotonic() - self._ledger_at > 3 or profile != self._ledger_profile:
            ledger = self._controller.data_dir / f"{profile}.sqlite3"
            rows = []
            if ledger.is_file():
                try:
                    with sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True) as conn:
                        for stamp, payload in conn.execute(
                            "SELECT timestamp_ms,payload FROM events "
                            "WHERE length(payload)<=131072 ORDER BY id DESC LIMIT 250"
                        ):
                            try:
                                event = json.loads(payload)
                            except (ValueError, TypeError):
                                continue
                            if isinstance(event, dict):
                                rows.append({"time_ms": stamp, **event})
                    for item in rows:
                        link = item.get("signal_key")
                        if not isinstance(link, str):
                            value = item.get("signal")
                            link = (
                                value if isinstance(value, str) else signal_key_from_fields(value)
                            )
                        if link:
                            try:
                                item["decision_id"] = paper_card_id(profile, link)
                            except ValueError:
                                pass
                except (OSError, ValueError, sqlite3.Error):
                    pass
            self._ledger_cache = rows
            self._ledger_at = time.monotonic()
            self._ledger_profile = profile
        for item in live.get("history", []):
            try:
                item["decision_id"] = walt_card_id(item.get("id"))
            except ValueError:
                pass
        return {
            "bot": snapshot,
            "market": market,
            "events": self._controller.get_events(after=int(after)),
            "history": self._ledger_cache,
            "live": live,
            "autobot": dict(self._autobot_state),
            "remote": self._remote.snapshot(),
            "trading_settings": self.trading_settings(),
            "executor": self._executor_state.snapshot(secure_available=self._secure_resume()),
            "network": self._network_snapshot(),
            "tray_autostart": self.tray_autostart_status(),
            "manual_ideas": self._manual.list(),
            "exchange": self._exchange.snapshot(snapshot, live, market),
            "workbench": self._workbench.snapshot(),
            "league": self._research_services.snapshot()
            if hasattr(self, "_research_services")
            else {"status": "stopped", "rows": []},
        }

    @staticmethod
    def _network_snapshot():
        from .go_transport import snapshot

        return snapshot()

    def decision_list(self, filters=None, limit=100, offset=0):
        return self._research_call(
            lambda: self._research_services.require("cards").list(filters, limit, offset)
        )

    def decision_detail(self, card_id):
        return self._research_call(lambda: self._research_services.require("cards").detail(card_id))

    def decision_chart(self, card_id):
        return self._research_call(lambda: self._research_services.require("cards").chart(card_id))

    def league_start(self, spec):
        return self._research_call(lambda: self._research_services.require("league").start(spec))

    def league_stop(self):
        return self._research_call(lambda: self._research_services.require("league").stop())

    def league_state(self):
        return self._research_call(lambda: self._research_services.require("league").snapshot())

    def league_detail(self, run_id=None):
        return self._research_call(lambda: self._research_services.require("league").detail(run_id))

    def get_strategies(self):
        from .strategy_catalog import get_strategy_catalog

        return {"ok": True, "items": get_strategy_catalog()}

    def strategy_parameters(self, mode):
        def read():
            profile = self._controller.get_snapshot().get("profile", "pro")
            cfg = self._controller._config(profile, apply_strategy_parameters=False)
            result = self._controller.strategy_preferences.get(mode, cfg.strategy)
            return {**result, "profile": profile, "editable": self.trading_settings()["editable"]}

        return self._research_call(read)

    def _write_strategy_parameters(self, mode, values, revision, *, reset=False):
        if self._closed:
            return {"ok": False, "message": "Приложение закрывается"}
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Дождитесь завершения запуска или нажмите «Стоп»"}
        try:
            with self._lifecycle_lock:
                if (
                    self._controller.get_snapshot().get("running")
                    or self._live.snapshot()["enabled"]
                ):
                    return {"ok": False, "message": "Сначала остановите алгоритм и ручные операции"}
                profile = self._controller.get_snapshot().get("profile", "pro")
                defaults = self._controller._config(
                    profile, apply_strategy_parameters=False
                ).strategy
                store = self._controller.strategy_preferences
                result = (
                    store.reset(mode, defaults, revision)
                    if reset
                    else store.save(mode, values, defaults, revision)
                )
                self._live.config = self._controller._config("guarded")
                self._clear_previews()
                self._executor_state.invalidate(
                    "Параметры стратегии изменились; нужен новый явный запуск"
                )
                self._start_approvals.clear()
                return {"ok": True, "result": {**result, "editable": True, "profile": profile}}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except (OSError, RuntimeError, sqlite3.Error):
            return {"ok": False, "message": "Не удалось сохранить параметры стратегии"}
        finally:
            self._autobot_lock.release()

    def save_strategy_parameters(self, mode, values, revision=None):
        return self._write_strategy_parameters(mode, values, revision)

    def reset_strategy_parameters(self, mode, revision=None):
        return self._write_strategy_parameters(mode, None, revision, reset=True)

    def _research_call(self, function, *args, **kwargs):
        if self._closed:
            return {"ok": False, "message": "Приложение закрывается"}
        try:
            result = function(*args, **kwargs)
            return {"ok": True, "result": result}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except (OSError, RuntimeError, TypeError, KeyError, sqlite3.Error):
            return {
                "ok": False,
                "message": "Раздел недоступен. Проверьте данные и повторите действие.",
            }

    def research_analytics(self, filters=None):
        return self._research_call(self._workbench.analytics, filters)

    def research_export(self, filters=None):
        return self._research_call(self._workbench.export_trades, filters)

    def research_open_export(self, file_id):
        def open_file():
            path = self._workbench.export_path(file_id)
            webbrowser.open(path.as_uri())
            return {"path": str(path)}

        return self._research_call(open_file)

    def research_note(self, trade_id, patch, revision=None):
        return self._research_call(self._workbench.journal_save, trade_id, patch, revision)

    def research_notes(self, filters=None, limit=100, offset=0):
        return self._research_call(
            lambda: self._workbench.require("journal").list_entries(filters, limit, offset)
        )

    def research_lab_start(self, spec, csv_text=None):
        return self._research_call(self._workbench.submit_lab, spec, csv_text)

    def research_lab_status(self, job_id=None):
        return self._research_call(self._workbench.lab_snapshot, job_id)

    def research_lab_cancel(self, job_id):
        return self._research_call(lambda: self._workbench.require("lab").cancel(job_id))

    def research_lab_export(self, job_id=None):
        return self._research_call(self._workbench.lab_export, job_id)

    def research_risk(self, spec):
        return self._research_call(self._workbench.risk_scenario, spec)

    def research_stress(self, spec, filters=None):
        return self._research_call(self._workbench.stress, spec, filters)

    def research_portfolio(self, mode="paper"):
        def report():
            bot, live, market = (
                self._controller.get_snapshot(),
                self._live.snapshot(),
                self._market.snapshot(),
            )
            exchange = self._exchange.snapshot(bot, live, market)
            return self._workbench.portfolio(mode, exchange, bot, live, market)

        return self._research_call(report)

    def research_quality(self):
        return self._research_call(self._workbench.data_quality)

    def research_correlations(self, symbols, bars=300):
        return self._research_call(self._workbench.correlations, symbols, bars)

    def workspace_action(self, action, values=None):
        def mutate():
            if not isinstance(values, dict):
                raise ValueError("Некорректные параметры рабочего места")
            store = self._workbench.require("workspace")
            revision = values.get("revision")
            if action == "get":
                return store.snapshot()
            if action == "create":
                return store.create(values.get("name"), values.get("copy_from"), revision)
            if action == "save":
                return store.save(values.get("id"), values.get("patch"), revision)
            if action == "activate":
                return store.activate(values.get("id"), revision)
            if action == "remove":
                return store.remove(values.get("id"), revision)
            if action == "import":
                return store.import_json(values.get("text"), revision)
            if action == "export":
                return self._workbench._export(store.export_json(), "json", "workspaces")
            raise ValueError("Неизвестное действие рабочего места")

        return self._research_call(mutate)

    def alert_action(self, action, values=None):
        def mutate():
            if not isinstance(values, dict):
                raise ValueError("Некорректные параметры оповещения")
            store = self._workbench.require("alerts")
            if action == "get":
                return store.snapshot()
            if action == "create":
                return store.create(values.get("spec"))
            if action == "update":
                return store.update(values.get("id"), values.get("patch"), values.get("revision"))
            if action == "delete":
                return store.delete(values.get("id"), values.get("revision"))
            raise ValueError("Неизвестное действие оповещения")

        return self._research_call(mutate)

    def trading_settings(self):
        try:
            settings = self._trading_preferences.get()
            settings["policy_valid"] = True
        except PolicyError as exc:
            return {
                "policy_valid": False,
                "policy_error": str(exc),
                "policy_fingerprint": exc.fingerprint,
                "recovery_fingerprint": exc.fingerprint,
                "revision": None,
                "profile_id": None,
                "profiles": [],
                "risk": {},
                "editable": False,
                "can_recover": True,
                "authorization_binding": self._grant_binding(),
            }
        settings["active_max_positions"] = self._live.config.risk.max_positions
        settings["active_risk"] = jsonable(self._live.config.risk)
        settings["active_strategy_mode"] = self._live.config.strategy.mode
        settings["editable"] = not (
            self._controller.get_snapshot().get("running")
            or self._live.snapshot()["enabled"]
            or self._autobot_lock.locked()
        )
        settings["authorization_binding"] = self._grant_binding()
        return settings

    def save_trading_settings(self, max_positions):
        return self.save_policy({"max_positions": max_positions})

    def save_policy(self, values):
        if not self._autobot_lock.acquire(blocking=False):
            return {
                "ok": False,
                "message": "Сначала нажмите «Стоп», затем сохраните лимит позиций.",
            }
        try:
            with self._lifecycle_lock:
                if (
                    self._controller.get_snapshot().get("running")
                    or self._live.snapshot()["enabled"]
                ):
                    return {
                        "ok": False,
                        "message": "Сначала нажмите «Стоп», затем сохраните лимит позиций.",
                    }
                self._trading_preferences.save_policy(values)
                self._active_grant = None
                self._live.config = self._trading_preferences.apply(
                    self._controller._config("guarded")
                )
                self._clear_previews()
                self._executor_state.invalidate("Настройки изменились; нужен новый явный запуск")
                self._start_approvals.clear()
                if hasattr(self._live, "set_policy_context"):
                    self._live.set_policy_context(self._entry_policy())
                return {
                    "ok": True,
                    "trading_settings": self.trading_settings(),
                    "message": ("Стратегия и ограничения риска сохранены. Применятся при запуске."),
                }
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except OSError:
            return {"ok": False, "message": "Не удалось сохранить лимит позиций."}
        finally:
            self._autobot_lock.release()

    def manual_idea_preview(self, idea_id, mode="walt"):
        try:
            with self._lifecycle_lock:
                preview = self._manual.preview(idea_id, mode)
            return {"ok": True, "preview": preview}
        except (ValueError, RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else "Не удалось проверить идею. Проверьте соединение и повторите анализ.",
            }

    def manual_idea_confirm(self, preview_id):
        try:
            with self._lifecycle_lock:
                result = self._manual.confirm(preview_id)
            return {"ok": True, "result": result}
        except (ValueError, RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else (
                    "Результат запроса неизвестен. Проверьте позиции и журнал. Не повторяйте вход."
                ),
            }

    def manual_idea_cancel(self, preview_id):
        return self._manual.cancel(preview_id)

    def _clear_previews(self):
        self._manual.clear()
        if hasattr(self, "_exchange"):
            self._exchange.clear()

    def exchange_preview(self, values):
        try:
            preview = self._exchange.preview(values)
            return {"ok": True, "preview": preview}
        except (ValueError, RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else "Не удалось проверить заявку. Проверьте соединение и состояние счёта.",
            }

    def exchange_confirm(self, preview_id):
        try:
            return {"ok": True, "result": self._exchange.confirm(preview_id)}
        except (ValueError, RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else "Результат запроса неизвестен. Проверьте позиции и журнал; повтор запрещён.",
            }

    def exchange_cancel(self, preview_id):
        try:
            return self._exchange.cancel(preview_id)
        except (ValueError, RuntimeError, OSError):
            return {
                "ok": False,
                "message": "Не удалось отменить предпросмотр. Проверьте состояние счёта.",
            }

    def exchange_orders(self, symbol):
        try:
            return {"ok": True, **self._exchange.orders(symbol)}
        except (ValueError, RuntimeError, OSError, KeyError, TypeError):
            return {
                "ok": False,
                "symbol": symbol,
                "orders": [],
                "message": "Не удалось прочитать заявки. Подключите Walt и обновите счёт.",
            }

    def exchange_connect(self):
        state = self._walt.snapshot()
        if state.get("connected") and state.get("trading_scope"):
            return {"ok": True, "message": "Walt уже подключён с торговым разрешением"}
        if state.get("status") == "connecting":
            return {"ok": False, "message": "Завершите текущее подключение Walt"}
        previous = getattr(self._walt, "_thread", None)
        if previous is not None and previous.is_alive():
            if not self._autobot_lock.acquire(blocking=False):
                return {"ok": False, "message": "Подключение или запуск уже выполняется"}
            self._live.disable()
            self._clear_previews()
            generation = self._live._generation

            def upgrade():
                try:
                    self._walt.disconnect()
                    previous.join(timeout=10)
                    if previous.is_alive():
                        self._autobot_state = {
                            "status": "error",
                            "message": "Соединение Walt ещё закрывается. Повторите подключение.",
                        }
                        return
                    if self._closed or generation != self._live._generation:
                        return
                    self._walt.connect(True)
                    self._live.start_monitor()
                except (ValueError, RuntimeError, OSError):
                    self._autobot_state = {
                        "status": "error",
                        "message": "Не удалось переключить Walt на торговое подключение",
                    }
                finally:
                    self._autobot_lock.release()

            threading.Thread(target=upgrade, daemon=True, name="walt-trade-connect").start()
            return {"ok": True, "message": "Переключаем Walt с чтения на торговое подключение"}
        return self.connect_walt(True)

    def exchange_funding(self):
        try:
            opened = webbrowser.open(WALT_URL)
        except (OSError, webbrowser.Error):
            opened = False
        return {
            "ok": bool(opened),
            "url": WALT_URL,
            "message": "В Walt выберите счёт агента Breakout Desk и нажмите «Пополнить».",
        }

    def exchange_enable(self, mode="walt"):
        if mode == "paper":
            return self.start_analysis()
        if mode != "walt":
            return {"ok": False, "message": "Выберите Paper или Walt"}
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Подключение или запуск уже выполняется"}
        try:
            generation = self._live._generation
            if self._live.snapshot().get("enabled"):
                return {"ok": True, "message": "Ручная торговля Walt уже доступна"}
            readiness = self._live.setup_account()
            if not readiness.get("ok"):
                return {
                    "ok": False,
                    "message": (
                        "Счёт агента ещё не готов. Завершите подключение Walt "
                        "и повторите через 30 секунд."
                    ),
                }
            self._configure_live_policy()
            self._live.enable("ВКЛЮЧИТЬ WALT", expected_generation=generation)
            self._controller.set_entries_paused(False)
            self._controller.set_auto_entries_paused(True)
            return {
                "ok": True,
                "message": "Ручная торговля Walt разрешена. Автобот запускается отдельно.",
            }
        except (ValueError, RuntimeError, OSError) as exc:
            return {
                "ok": False,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else "Завершите подключение Walt с торговым разрешением.",
            }
        finally:
            self._autobot_lock.release()

    def start_analysis(self):
        generation = self._live._generation
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Дождитесь завершения запуска или нажмите «Стоп»"}
        try:
            self._controller.set_auto_entries_paused(True)
            if self._live.snapshot().get("automatic"):
                self._live.disable()
                generation += 1
            self._revoke_resume("Выбран режим анализа; нужен новый явный запуск торговли")
            with self._lifecycle_lock:
                if generation != self._live._generation:
                    return {"ok": False, "message": "Запуск анализа отменён командой остановки"}
                self._clear_previews()
                self._controller.set_entries_paused(False)
                current = self._controller.get_snapshot()
                if not current.get("running"):
                    self._controller.start("pro", False)
                self._autobot_state = {
                    "status": "analysis",
                    "message": "Анализ работает. Автоматические входы выключены.",
                }
            return {"ok": True, "message": self._autobot_state["message"]}
        except (ValueError, RuntimeError, OSError):
            return {
                "ok": False,
                "message": "Не удалось запустить данные. Проверьте состояние сканера.",
            }
        finally:
            self._autobot_lock.release()

    def telegram_control(self, enabled, owner_id=None):
        try:
            if enabled:
                owner = owner_id or self._controller.load_settings().get("chat_id", "")
                result = self._remote.enable(self._token(""), owner)
            else:
                result = self._remote.disable()
            return {"ok": True, "remote": result, "message": result["message"]}
        except (ValueError, RuntimeError, OSError):
            if enabled:
                remote = self._remote.snapshot()
                if (
                    remote.get("status") == "error" or remote.get("error_code") == "already_running"
                ) and isinstance(remote.get("message"), str):
                    return {"ok": False, "remote": remote, "message": remote["message"]}
            else:
                return {"ok": False, "message": "Не удалось отключить Telegram-пульт."}
            return {"ok": False, "message": "Нужны токен и числовой ID вашего личного чата."}

    def start_autobot(self, preview_id=None, *, _resume=False):
        try:
            policy = self._approval_policy()
            approved_grant = self._grant_binding()
            if approved_grant is None:
                raise ValueError("Не удалось проверить привязку авторизации Walt")
            if self._executor_state.raw()["role"] != "executor":
                raise ValueError("Это устройство не является исполнителем")
            if _resume:
                if not self._executor_state.resume_allowed(
                    policy, self._grant_binding(), secure_available=self._secure_resume()
                ):
                    raise ValueError("Сохранённое разрешение не подходит для автопродолжения")
            else:
                preview = (
                    self._start_approvals.pop(preview_id, None)
                    if isinstance(preview_id, str)
                    else None
                )
                if (
                    not preview
                    or preview["expires_ms"] <= time.time_ns() // 1_000_000
                    or policy_fingerprint(preview["policy"]) != policy_fingerprint(policy)
                    or preview["account_binding"] != self._grant_binding()
                ):
                    raise ValueError("Условия запуска изменились или истекли. Проверьте их заново")
        except (ValueError, OSError) as exc:
            return {"ok": False, "message": str(exc)}
        if self._live.snapshot()["automatic"]:
            return {"ok": True, "message": "Автобот Walt уже работает"}
        if not self._autobot_lock.acquire(blocking=False):
            return {"ok": False, "message": "Запуск уже выполняется"}
        self._autobot_cancel.clear()
        generation = self._live._generation
        self._autobot_state = {"status": "starting", "message": "Проверяем подключение Walt"}

        def worker():
            try:
                connected = self._walt.snapshot()
                if not connected["connected"] or not connected["trading_scope"]:
                    if _resume:
                        raise LiveBlocked(
                            "Прежнее подключение не восстановлено; автоматический запуск отменён"
                        )
                    if self._walt._thread and self._walt._thread.is_alive():
                        self._walt.disconnect()
                        deadline = time.monotonic() + 10
                        while (
                            self._walt._thread
                            and self._walt._thread.is_alive()
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.1)
                    self._walt.connect(True)
                    self._live.start_monitor()
                    deadline = time.monotonic() + 245
                    while not self._walt.snapshot()["connected"]:
                        if self._autobot_cancel.is_set():
                            return
                        if (
                            self._walt.snapshot()["status"] == "error"
                            or time.monotonic() > deadline
                        ):
                            raise LiveBlocked(
                                "Не завершена авторизация Walt. Повторите запуск после подключения."
                            )
                        self._autobot_state["message"] = (
                            "Завершите разовую авторизацию Walt в браузере"
                        )
                        time.sleep(0.5)
                if self._autobot_cancel.is_set():
                    return
                current_policy = self._approval_policy()
                if policy_fingerprint(current_policy) != policy_fingerprint(policy):
                    raise LiveBlocked("Настройки риска изменились во время подключения")
                self._live.config = self._controller._config("guarded")
                self._active_grant = approved_grant
                if hasattr(self._live, "set_policy_context"):
                    self._live.set_policy_context(self._entry_policy())
                deadline = time.monotonic() + 130
                while not self._live.setup_account()["ok"]:
                    if self._autobot_cancel.is_set():
                        return
                    if time.monotonic() > deadline:
                        raise LiveBlocked("Счёт Walt пока не готов. Повторите запуск позже.")
                    self._autobot_state["message"] = "Ожидаем готовность счёта агента Walt"
                    self._autobot_cancel.wait(30)
                current = self._controller.get_snapshot()
                if current["running"] and current["profile"] != "pro":
                    self._controller.stop()
                    deadline = time.monotonic() + 20
                    while (
                        self._controller.get_snapshot()["running"] and time.monotonic() < deadline
                    ):
                        time.sleep(0.1)
                if self._autobot_cancel.is_set():
                    return
                self._live.enable_automatic(expected_generation=generation)
                with self._lifecycle_lock:
                    if self._autobot_cancel.is_set():
                        self._live.disable()
                        return
                    if self._grant_binding() != approved_grant:
                        raise LiveBlocked(
                            "Авторизация Walt изменилась во время запуска; проверьте условия заново"
                        )
                    if policy_fingerprint(self._approval_policy()) != policy_fingerprint(policy):
                        raise LiveBlocked(
                            "Настройки изменились во время запуска; проверьте условия заново"
                        )
                    self._controller.set_entries_paused(False)
                    self._controller.set_auto_entries_paused(True)
                    if not self._controller.get_snapshot()["running"]:
                        self._controller.start("pro", False)
                    self._autobot_state = {
                        "status": "running",
                        "message": "Автобот Walt работает. Ожидаем сигнал выбранной стратегии.",
                    }
                    try:
                        self._executor_state.authorize(policy, approved_grant)
                    except (ValueError, OSError, RuntimeError):
                        self._autobot_state["message"] += (
                            " Автопродолжение недоступно: разрешение не сохранено."
                        )
            except (ValueError, RuntimeError, OSError) as exc:
                self._live.disable()
                if self._autobot_cancel.is_set():
                    return
                self._autobot_state = {
                    "status": "error",
                    "message": str(exc)
                    if isinstance(exc, LiveBlocked)
                    else "Не удалось запустить автобота",
                }
            finally:
                self._autobot_lock.release()

        threading.Thread(target=worker, daemon=True, name="autobot-start").start()
        return {"ok": True, "message": "Запускаем автобота Walt"}

    def stop_autobot(self):
        # Interrupt the execution generation before waiting for a slow preview/UI call.
        self._autobot_cancel.set()
        self._live.disable()
        self._controller.stop()
        persistence_error = False
        try:
            self._executor_state.invalidate("Остановлено пользователем; нужен новый явный запуск")
        except (ValueError, OSError, RuntimeError):
            persistence_error = True
        self._start_approvals.clear()
        with self._lifecycle_lock:
            self._clear_previews()
            if self._walt.snapshot()["status"] == "connecting":
                self._walt.disconnect()
            self._autobot_state = {
                "status": "stopped",
                "message": "Автобот остановлен. Позиции Walt и их SL/TP сохранены.",
            }
            if persistence_error:
                self._autobot_state["message"] += (
                    " Не удалось сохранить отмену автопродолжения; отключите его перед закрытием."
                )
        return {"ok": True, "message": self._autobot_state["message"]}

    def pause_entries(self, paused=True):
        self._controller.set_entries_paused(bool(paused))
        if paused:
            self._live.disable()
            self._clear_previews()
            self._revoke_resume("Входы приостановлены владельцем; автопродолжение отменено")
        return {"ok": True, "message": "Новые входы приостановлены" if paused else "Пауза снята"}

    def connect_walt(self, trading=False):
        try:
            self._walt.connect(bool(trading))
            self._live.start_monitor()
            return {"ok": True, "message": "Завершите авторизацию Walt в браузере."}
        except (ValueError, RuntimeError, OSError):
            return {"ok": False, "message": "Подключение уже запущено или недоступно."}

    def disconnect_walt(self):
        self._live.disable()
        self._clear_previews()
        self._walt.disconnect()
        self._revoke_resume("Walt отключён владельцем; нужен новый явный запуск")
        return {"ok": True, "message": "Walt отключён. Позиции не изменены."}

    def live_action(self, action, values=None):
        values = values if isinstance(values, dict) else {}
        try:
            if action == "refresh":
                result = self._live.refresh()
            elif action == "setup":
                result = self._live.setup_account()
            elif action == "enable":
                if not self._autobot_lock.acquire(blocking=False):
                    return {"ok": False, "message": "Подключение или запуск уже выполняется"}
                try:
                    if not self._live.snapshot().get("enabled"):
                        self._configure_live_policy()
                    result = self._live.enable(values.get("acknowledgement"))
                finally:
                    self._autobot_lock.release()
            elif action == "disable":
                result = self._live.disable()
                self._clear_previews()
                self._revoke_resume("Операции отключены владельцем; автопродолжение отменено")
            elif action == "open":
                result = self._live.prepare_open(
                    str(values.get("symbol", "")),
                    str(values.get("side", "")),
                    values.get("stop"),
                    values.get("target"),
                )
            elif action == "close":
                result = self._live.prepare_close(str(values.get("symbol", "")))
            elif action == "protect":
                result = self._live.prepare_protection(
                    str(values.get("symbol", "")), values.get("stop"), values.get("target")
                )
            elif action == "confirm":
                result = self._live.execute(str(values.get("id", "")))
            elif action == "cancel":
                result = self._live.cancel(str(values.get("id", "")))
            else:
                return {"ok": False, "message": "Неизвестное действие"}
            return {"ok": True, "result": result}
        except LiveBlocked as exc:
            return {"ok": False, "message": str(exc)}
        except (ValueError, RuntimeError, OSError, KeyError, TypeError):
            return {
                "ok": False,
                "message": "Действие Walt не завершено. Проверьте соединение и состояние счёта.",
            }

    def profile_config(self, profile):
        try:
            cfg = self._controller._config(str(profile))
            return {
                "ok": True,
                "actual_config": {
                    "strategy": jsonable(cfg.strategy),
                    "risk": jsonable(cfg.risk),
                    "advanced": jsonable(getattr(cfg, "advanced", None)),
                },
            }
        except (ValueError, RuntimeError, OSError):
            return {"ok": False}

    def get_history(self, symbol="BTC", interval="5m", limit=400):
        try:
            rows = self._market.history(str(symbol), str(interval), int(limit))
            return {
                "ok": True,
                "symbol": symbol,
                "interval": interval,
                "data": rows,
                "source": "Hyperliquid",
                "received_ms": int(time.time() * 1000),
            }
        except (ValueError, RuntimeError, OSError):
            return {
                "ok": False,
                "symbol": symbol,
                "interval": interval,
                "error": "История временно недоступна. Проверьте сеть и повторите загрузку.",
            }

    def _token(self, incoming):
        provided = str(incoming or "").strip()
        if provided:
            self._session_token = provided
        return provided or self._session_token or self._controller.load_settings().get("token", "")

    def start_bot(self, profile="guarded", telegram_enabled=False, token="", chat_id=""):
        generation = self._live._generation
        with self._lifecycle_lock:
            if generation != self._live._generation:
                return {"ok": False, "message": "Запуск Paper отменён командой остановки"}
            return self._start_paper_bot(profile, telegram_enabled, token, chat_id)

    def _start_paper_bot(self, profile, telegram_enabled, token, chat_id):
        if self._autobot_lock.locked():
            return {"ok": False, "message": "Дождитесь запуска Walt или сначала нажмите «Стоп»."}
        if self._live.snapshot()["automatic"]:
            return {
                "ok": False,
                "message": "Сначала остановите автобота Walt для перехода в paper.",
            }
        try:
            current = self._controller.get_snapshot()
            if current.get("running"):
                if current.get("profile") != str(profile):
                    return {"ok": False, "message": "Сначала остановите текущий профиль"}
                self._controller.set_auto_entries_paused(False)
                self._controller.set_entries_paused(False)
                return {"ok": True, "message": "Автобот Paper включён на текущем счёте"}
            self._controller.set_auto_entries_paused(False)
            self._controller.set_entries_paused(False)
            started = self._controller.start(
                str(profile), bool(telegram_enabled), self._token(token), str(chat_id)
            )
            return {
                "ok": started,
                "message": "Paper-бот запущен" if started else "Бот уже работает",
            }
        except (ValueError, RuntimeError, OSError):
            return {
                "ok": False,
                "message": "Проверьте профиль и настройки Telegram перед запуском.",
            }

    def stop_bot(self):
        if self._live.snapshot()["automatic"]:
            return self.stop_autobot()
        self._live.disable()
        self._controller.stop()
        self._revoke_resume("Бот остановлен владельцем; нужен новый явный запуск")
        with self._lifecycle_lock:
            self._clear_previews()
        return {"ok": True, "message": "Останавливаем paper-бота. Виртуальные позиции сохраняются."}

    def run_demo(self):
        return {
            "ok": self._controller.run_demo(),
            "message": "Офлайн-демо: искусственные данные, виртуальные средства.",
        }

    def save_settings(self, settings):
        if not isinstance(settings, dict):
            return {"ok": False, "message": "Некорректные настройки"}
        values = {
            key: settings.get(key)
            for key in ("profile", "telegram_enabled", "chat_id", "remember_token")
        }
        values["token"] = self._token(settings.get("token"))
        try:
            saved = self._controller.save_settings(values)
            return {
                "ok": True,
                "message": "Настройки сохранены. Уведомления применятся при следующем запуске.",
                "token_persisted": bool(saved.get("remember_token")),
            }
        except (ValueError, RuntimeError, OSError):
            return {"ok": False, "message": "Проверьте токен, Chat ID и paper-профиль."}

    def tray_autostart_status(self):
        from . import autostart

        return {
            "ok": True,
            "supported": autostart.supported(),
            "enabled": autostart.status(),
        }

    def set_tray_autostart(self, enabled):
        from . import autostart

        try:
            if not isinstance(enabled, bool):
                raise ValueError("Некорректное значение")
            if not autostart.supported():
                return {"ok": False, "message": "Автозапуск доступен только в Windows"}
            changed = autostart.enable() if enabled else autostart.disable()
            if not changed:
                return {"ok": False, "message": "Не удалось изменить автозапуск"}
            return {
                "ok": True,
                "enabled": autostart.status(),
                "message": (
                    "При включении ноутбука приложение запустится в трее"
                    if enabled
                    else "Автозапуск отключён"
                ),
            }
        except (OSError, RuntimeError, ValueError):
            return {"ok": False, "message": "Не удалось изменить автозапуск"}

    def telegram_check(self, token="", chat_id=""):
        try:
            self._controller.test_telegram(self._token(token), str(chat_id), send_test=False)
            return {"ok": True, "message": "Проверяем подключение без отправки сообщений…"}
        except (ValueError, RuntimeError, OSError):
            return {"ok": False, "message": "Укажите корректный токен Telegram."}

    def telegram_find_chat(self, token=""):
        if self._remote.snapshot()["running"]:
            return {
                "ok": False,
                "message": "Пульт уже привязан к владельцу. Поиск чата сейчас не требуется.",
            }
        try:
            self._controller.detect_telegram_chat(self._token(token))
            return {"ok": True, "message": "Ищем входящий /start в вашем боте…"}
        except (ValueError, RuntimeError, OSError):
            return {"ok": False, "message": "Укажите корректный токен Telegram."}

    def telegram_send_test(self, token="", chat_id=""):
        try:
            self._controller.test_telegram(self._token(token), str(chat_id), send_test=True)
            return {"ok": True, "message": "Отправляем тестовое PAPER-сообщение…"}
        except (ValueError, RuntimeError, OSError):
            return {"ok": False, "message": "Для тестового сообщения нужны токен и Chat ID."}

    def tradingview(self):
        webbrowser.open("https://www.tradingview.com/")
        return {"ok": True}

    def wallet_settings(self):
        return self._wallet.snapshot()

    def save_wallet_settings(self, values):
        try:
            settings = self._wallet.save_settings(values)
            return {
                "ok": True,
                "settings": settings,
                "message": "Настройки сохранены локально. Реальные операции отключены.",
            }
        except (ValueError, RuntimeError, OSError):
            return {
                "ok": False,
                "message": "Проверьте HTTPS-адреса и поля ключей. Настройки не сохранены.",
            }

    def validate_wallet_settings(self, values):
        try:
            settings = self._wallet.validate_settings(values)
            return {"ok": True, "settings": settings, "message": settings["message"]}
        except (ValueError, RuntimeError, OSError):
            return {
                "ok": False,
                "message": "Проверьте формат полей: публичные HTTPS-адреса без ключей в URL.",
            }

    def open_reference(self, book):
        if not isinstance(book, str) or book not in REFERENCES:
            return {"ok": False}
        webbrowser.open(REFERENCES[book])
        return {"ok": True}

    def _start_market(self):
        self._market.start()
        self._workbench.start()
        # Restoring saved credentials never opens a browser, registers a client or
        # changes the grant. A fresh install has no receipt and stays disarmed.
        restore = getattr(self._walt, "connect_saved", None)
        if callable(restore):
            try:
                restore(trading=True)
                self._live.start_monitor()
            except (ValueError, RuntimeError, OSError):
                pass
        self._schedule_resume()
        settings = self._controller.load_settings()
        if settings.get("token"):
            self._controller.test_telegram(settings["token"], settings.get("chat_id", ""))
            if self._remote.snapshot()["enabled"]:
                try:
                    self._remote.enable(settings["token"], self._remote.snapshot()["owner_id"])
                except (ValueError, RuntimeError, OSError):
                    pass

    def _schedule_resume(self):
        if self._resume_attempted:
            return
        self._resume_attempted = True
        state = self._executor_state.snapshot(secure_available=True)
        if not (
            state.get("authorized")
            and state.get("auto_resume")
            and state.get("role") == "executor"
            and state.get("resume_available")
        ):
            return
        self._autobot_state = {
            "status": "restoring",
            "message": "Восстанавливаем прежнюю авторизацию и сверяем счёт Walt",
        }

        def resume():
            deadline = time.monotonic() + 150
            while (
                not self._closed
                and not self._autobot_cancel.is_set()
                and time.monotonic() < deadline
            ):
                try:
                    connection = self._walt.snapshot()
                    if connection.get("status") in {"auth_required", "error"}:
                        break
                    if not connection.get("connected"):
                        self._autobot_cancel.wait(0.5)
                        continue
                    policy = self._approval_policy()
                    if not self._executor_state.resume_allowed(
                        policy, self._grant_binding(), secure_available=self._secure_resume()
                    ):
                        break
                    self._live.refresh()
                    recovery = self._live.reconcile_uncertain()
                    if recovery.get("remaining") or self._live.snapshot().get("pending"):
                        break
                    if self._autobot_cancel.is_set() or self._closed:
                        return
                    result = self.start_autobot(_resume=True)
                    if result.get("ok"):
                        return
                    break
                except (ValueError, RuntimeError, OSError, sqlite3.Error):
                    self._autobot_cancel.wait(2)
            if not self._closed and not self._autobot_cancel.is_set():
                self._autobot_state = {
                    "status": "stopped",
                    "message": (
                        "Автопродолжение остановлено: авторизация, политика "
                        "или сверка не подтверждены. Проверьте счёт и запустите вручную."
                    ),
                }

        threading.Thread(target=resume, daemon=True, name="walt-approved-resume").start()

    def _on_live_event(self, event):
        self._controller._event(event)

    def _scanner_event(self, event):
        if event.get("type") in {"error", "shutdown"}:
            self._clear_previews()
        if event.get("type") in {"error", "shutdown"} and self._live.snapshot()["automatic"]:
            self._live.disable()
            self._autobot_state = {
                "status": "error",
                "message": "Сканер остановлен. Автоторговля Walt отключена.",
            }
            self._remote.notify({"type": "live_halt", "reason": self._autobot_state["message"]})

    def _shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._autobot_cancel.set()
        self._live.disable()
        self._controller.stop()
        if hasattr(self, "_research_services"):
            self._research_services.shutdown()
        if hasattr(self, "_workbench"):
            self._workbench.shutdown()
        self._clear_previews()
        self._session_token = ""
        self._wallet.clear_session()
        self._remote.shutdown()
        self._live.shutdown()
        self._walt.disconnect()
        self._market.stop()
        deadline = time.monotonic() + 16
        while self._controller.get_snapshot().get("running") and time.monotonic() < deadline:
            time.sleep(0.1)


def main(argv=None):
    from .native_app import main as native_main

    return native_main(argv)


if __name__ == "__main__":
    main()
