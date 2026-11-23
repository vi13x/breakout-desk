"""Application services for research, personal records and local price alerts."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from uuid import uuid4

from .analytics import (
    TradeAnalytics,
    analyse_execution_history,
    export_trades_csv,
    filter_trades,
    normalize_paper_events,
)
from .portfolio_insights import correlation_matrix, market_quality, portfolio_report
from .price_alerts import PriceAlertStore
from .research_lab import ResearchLab, demo_candles, read_csv
from .simulation import monte_carlo, risk_scenario
from .trade_journal import TradeJournal
from .workspace import WorkspaceStore

PROFILES = {"guarded", "isolated", "catalog", "pro"}


def now_ms():
    return time.time_ns() // 1_000_000


class Workbench:
    def __init__(self, controller, market, live, *, emit=None):
        self.controller, self.market, self.live = controller, market, live
        self.directory = controller.data_dir / "workbench"
        self.directory.mkdir(parents=True, exist_ok=True)
        self._emit = emit or (lambda event: None)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._errors = {}
        self._last_alert_check = None
        self._fetch_lock = threading.Lock()
        self._analytics_cache = {}
        config = controller._config("pro")
        catalog = market.snapshot().get("catalog", [])
        symbols = {
            row["symbol"]
            for row in catalog
            if isinstance(row, dict) and isinstance(row.get("symbol"), str)
        }
        self.symbols = symbols or set(config.symbols)
        self.workspace = self._optional(
            "workspace",
            lambda: WorkspaceStore(
                self.directory / "workspaces.json", allowed_symbols=self.symbols
            ),
        )
        self.alerts = self._optional(
            "alerts",
            lambda: PriceAlertStore(
                self.directory / "price-alerts.sqlite3", allowed_symbols=self.symbols
            ),
        )
        self.journal = self._optional(
            "journal", lambda: TradeJournal(self.directory / "analytics-journal.sqlite3")
        )
        self.lab = self._optional("lab", lambda: ResearchLab(config, self.directory / "lab"))

    def _optional(self, name, factory):
        try:
            return factory()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            self._errors[name] = "Личное хранилище недоступно. Торговые данные не изменены."
            return None

    def require(self, name):
        service = getattr(self, name)
        if service is None:
            raise ValueError(self._errors.get(name, "Этот раздел недоступен"))
        return service

    def snapshot(self):
        with self._lock:
            errors = dict(self._errors)
            checked = self._last_alert_check
        result = {"errors": errors, "last_alert_check_ms": checked, "alerts_enabled": 0}
        try:
            result["workspaces"] = self.require("workspace").snapshot()
        except (ValueError, OSError):
            result["errors"]["workspace"] = "Не удалось прочитать рабочие места"
        try:
            alerts = self.require("alerts").list()
            result["alerts_enabled"] = sum(item.get("enabled") is True for item in alerts)
            result["alerts_total"] = len(alerts)
        except (ValueError, OSError, sqlite3.Error):
            result["errors"]["alerts"] = "Не удалось прочитать ценовые оповещения"
        if self.lab is not None:
            try:
                result["lab"] = self.lab.status()
            except (ValueError, OSError, RuntimeError):
                result["errors"]["lab"] = "Не удалось прочитать состояние исследования"
        return result

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop.clear()

        def monitor():
            while not self._stop.is_set():
                try:
                    if self.alerts is not None:
                        stamp = now_ms()
                        events = self.alerts.evaluate(self.market.snapshot(), stamp)
                        with self._lock:
                            self._last_alert_check = stamp
                            self._errors.pop("alerts", None)
                        for event in events:
                            self._emit(event)
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    with self._lock:
                        self._errors["alerts"] = "Проверка оповещений задерживается"
                self._stop.wait(1)

        self._thread = threading.Thread(target=monitor, daemon=True, name="local-price-alerts")
        self._thread.start()
        return True

    def shutdown(self):
        self._stop.set()
        if self.lab is not None:
            self.lab.shutdown()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def _paper_events(self, profile):
        if not isinstance(profile, str) or profile not in PROFILES:
            raise ValueError("Выберите виртуальный счёт")
        path = self.controller.data_dir / f"{profile}.sqlite3"
        if not path.exists():
            return [], {"events": 0, "limited": False}
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as conn:
            rows = conn.execute(
                "SELECT id,timestamp_ms,payload FROM events ORDER BY id DESC LIMIT 10001"
            ).fetchall()
        limited = len(rows) > 10_000
        events = []
        for ident, stamp, payload in reversed(rows[:10_000]):
            try:
                item = json.loads(payload)
                if isinstance(item, dict):
                    events.append({"id": ident, "time_ms": stamp, "event": item})
            except (ValueError, TypeError):
                continue
        return events, {"events": len(events), "limited": limited}

    def analytics(self, filters=None):
        filters = dict(filters or {})
        profile = filters.pop("profile", self.controller.get_snapshot().get("profile", "pro"))
        events, info = self._paper_events(profile)
        normalized = normalize_paper_events(events, profile=profile)
        trades = normalized["trades"]
        cfg = self.controller._config(profile)
        dashboard = TradeAnalytics().analyse(
            trades, initial_equity=cfg.initial_balance, filters=filters
        )
        selected = dashboard.get("trades", [])
        try:
            notes = []
            journal = self.require("journal")
            # A global first page drops older notes as soon as the journal grows
            # past 500 rows. Query only the selected trades, in bounded batches.
            for offset in range(0, len(selected), 500):
                ids = [trade["id"] for trade in selected[offset : offset + 500]]
                notes.extend(journal.list_entries({"trade_ids": ids}, limit=500)["items"])
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            notes = []
            dashboard.setdefault("issues", []).append({"code": "journal_unavailable"})
        by_id = {item["trade_id"]: item for item in notes}
        for trade in selected:
            trade["review"] = by_id.get(trade.get("id"))
        dashboard.update(
            profile=profile,
            ledger=info,
            normalization=normalized.get("counts", {}),
            execution=analyse_execution_history(self.live.snapshot().get("history", [])),
        )
        dashboard["issues"] = [*dashboard.get("issues", []), *normalized.get("issues", [])]
        with self._lock:
            self._analytics_cache[profile] = {"trades": trades, "updated_ms": now_ms()}
        return dashboard

    def journal_save(self, trade_id, patch, expected_revision=None):
        return self.require("journal").save_entry(trade_id, patch, expected_revision)

    def export_trades(self, filters=None):
        filters = dict(filters or {})
        profile = filters.pop("profile", self.controller.get_snapshot().get("profile", "pro"))
        events, _ = self._paper_events(profile)
        trades = normalize_paper_events(events, profile=profile)["trades"]
        selected = filter_trades(trades, filters)
        content = export_trades_csv(selected, include_bom=False)
        return self._export(content, "csv", f"trades-{profile}")

    def _export(self, content, extension, prefix):
        if (
            extension not in {"csv", "json"}
            or not isinstance(content, str)
            or len(content) > 20_000_000
        ):
            raise ValueError("Неверный размер экспорта")
        directory = (self.directory / "exports").resolve()
        directory.mkdir(exist_ok=True)
        name = f"{prefix}-{now_ms()}-{uuid4().hex[:8]}.{extension}"
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", name):
            raise ValueError("Неверное имя экспорта")
        path = directory / name
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(
            ("\ufeff" + content.lstrip("\ufeff")).encode("utf-8")
            if extension == "csv"
            else content.encode("utf-8")
        )
        temporary.replace(path)
        return {
            "file_id": name,
            "path": str(path),
            "rows": content.count("\n") if extension == "csv" else None,
        }

    def export_path(self, file_id):
        if not isinstance(file_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,150}\.(csv|json)", file_id
        ):
            raise ValueError("Файл экспорта не найден")
        directory = (self.directory / "exports").resolve()
        path = (directory / file_id).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            raise ValueError("Файл экспорта не найден")
        return path

    def submit_lab(self, spec, csv_text=None):
        if not isinstance(spec, dict):
            raise ValueError("Параметры исследования должны быть объектом")
        spec = dict(spec)
        symbol = spec.get("symbol", "BTC")
        if not isinstance(symbol, str) or symbol not in self.symbols:
            raise ValueError("Выберите рынок из каталога")
        source, bars = spec.get("source", "demo"), spec.get("bars", 1000)
        if type(bars) is not int or not 100 <= bars <= 20_000:
            raise ValueError("Для исследования нужно от 100 до 20000 свечей")
        if not self._fetch_lock.acquire(blocking=False):
            raise ValueError("История для другого исследования уже загружается")
        try:
            active = self.require("lab").status()
            if active.get("status") in {"queued", "running", "cancelling"}:
                raise ValueError("Сначала завершите или отмените текущее исследование")
            if source == "public":
                if bars > 1000:
                    raise ValueError(
                        "Публичная загрузка ограничена 1000 свечами. "
                        "Для большей истории используйте CSV"
                    )
                rows = self.market.history(symbol, "1m", bars, select=False)
                rows = [row for row in rows if int(row["time"]) * 1000 + 60_000 <= now_ms()]
            elif source == "demo":
                rows = demo_candles(symbol=symbol, count=bars, seed=42)
            elif source == "csv":
                if not isinstance(csv_text, str) or len(csv_text.encode("utf-8")) > 3_000_000:
                    raise ValueError("CSV должен быть текстом размером не более 3 МБ")
                rows = read_csv(csv_text, symbol)
            else:
                raise ValueError("Выберите источник истории")
            return self.require("lab").submit(spec, rows)
        finally:
            self._fetch_lock.release()

    def lab_snapshot(self, job_id=None):
        return self.require("lab").snapshot(job_id)

    def lab_export(self, job_id=None):
        job = self.lab_snapshot(job_id)
        if not job.get("result") or job.get("status") != "completed":
            raise ValueError("Экспорт доступен после завершения исследования")
        return self._export(
            json.dumps(job["result"], ensure_ascii=False, indent=2), "json", "research"
        )

    def risk_scenario(self, spec):
        return risk_scenario(spec)

    def stress(self, spec, filters=None):
        dashboard = self.analytics(filters)
        pnls = [row["net_pnl"] for row in dashboard.get("trades", [])]
        if not pnls:
            raise ValueError("Для стресс-теста нужны закрытые виртуальные сделки")
        return monte_carlo(pnls, spec)

    def portfolio(self, mode, exchange, bot, live, market):
        if mode not in {"paper", "walt"}:
            raise ValueError("Выберите Paper или Walt")
        with self.live._lock:
            contracts = dict(self.live._contracts)
        return portfolio_report(
            exchange.get("positions", {}).get(mode, []),
            bot.get("account", {}) if mode == "paper" else live.get("account", {}),
            market,
            live.get("risk_policy", {}),
            now_ms(),
            mode=mode,
            contracts=contracts,
        )

    def data_quality(self):
        return market_quality(self.market.snapshot(), now_ms())

    def correlations(self, symbols, bars=300):
        if (
            not isinstance(symbols, list)
            or not 2 <= len(symbols) <= 4
            or any(not isinstance(symbol, str) for symbol in symbols)
            or len(set(symbols)) != len(symbols)
            or any(symbol not in self.symbols for symbol in symbols)
            or type(bars) is not int
            or not 50 <= bars <= 1000
        ):
            raise ValueError("Выберите 2–4 разных рынка и от 50 до 1000 свечей")
        histories = {}
        stamp = now_ms()
        for symbol in symbols:
            rows = self.market.history(symbol, "1m", bars, select=False)
            histories[symbol] = [row for row in rows if int(row["time"]) * 1000 + 60_000 <= stamp]
        return correlation_matrix(histories)
