"""Walt live operations: fresh preview, explicit owner approval, durable intent log.

This module never executes a request during connection, refresh or arming. Each
execution consumes one local approval handle and one server confirmation token.
"""

from __future__ import annotations

import copy
import json
import queue
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from .decision_cards import decision_metadata as make_decision_metadata
from .live_planning import LiveBlocked, available_balance, expiry_ms, millis, plan_open
from .models import ZERO, dec, jsonable
from .position_loop import PositionCheckLoop
from .position_policy import capture_position_policy, policy_context, recorded_position_policy
from .protection_math import convert_margin_roi, plan_margin_roi_open, validate_frozen_roi_open
from .store import ProcessLock
from .walt_mcp import WaltConnectionError


class LiveExecution:
    def __init__(self, client, data_dir, config, emit=None):
        self.client, self.config = client, config
        self.path = Path(data_dir) / "live-actions.sqlite3"
        self.skip_log = self.path.parent / "live-skips.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._operation_lock = threading.RLock()
        self._execution_owner = None
        self._policy_context = None
        self._policy_validator = None
        self._pending = {}
        self._armed = False
        self._automatic = False
        self._generation = 0
        self._signals = queue.Queue(maxsize=20)
        self._seen_signals = set()
        self._seen_order = deque(maxlen=20_000)
        self._auto_thread = None
        self._account = {"available": None, "currency": None, "positions": [], "updated_ms": None}
        self._contracts = {}
        self._contracts_at = 0.0
        self._message = "Walt не подключён"
        self._emit = emit or (lambda event: None)
        self._thread = None
        self._stop = threading.Event()
        self._management_lock = threading.Lock()
        self._management = {
            "account": copy.deepcopy(self._account),
            "openings": {},
            "closed": {},
            "in_flight": False,
            "revision": 0,
        }
        self._exit_jobs = queue.Queue(maxsize=10)
        self._exit_lock = threading.Lock()
        self._exit_keys = set()
        self._exit_retry_after = {}
        self._sync_retry_at = 0.0
        self._monitor_started_ms = millis()
        self._last_recovery_at = 0.0
        self._marks = {}
        self._account_sync = {
            "target_interval_seconds": 1,
            "in_flight": False,
            "last_success_ms": None,
            "account_read_ms": None,
            "last_duration_ms": None,
            "backoff_seconds": 0,
            "failures": 0,
            "status": "waiting",
            "last_attempt_ms": None,
            "last_error_class": None,
            "last_error_code": None,
            "last_recovery_request_ms": None,
            "recovery_status": "not_requested",
        }
        self._position_loop = PositionCheckLoop(
            self._inspection_context,
            self._inspect_position,
            self._on_position_cycle,
            interval_seconds=1,
            workers=4,
            max_snapshot_age_ms=5000,
        )
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY, "
                "created_ms INTEGER, state TEXT, summary TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY CHECK(id=1), "
                "payload TEXT NOT NULL)"
            )
        self._uncertain = self._has_uncertain()

    def set_policy_context(self, context):
        value = policy_context(context)
        with self._lock:
            if self._armed or self._automatic:
                raise LiveBlocked("Сначала остановите реальные операции")
            self._policy_context = value
        return copy.deepcopy(value)

    def set_policy_validator(self, validator):
        if validator is not None and not callable(validator):
            raise ValueError("Проверка политики должна быть вызываемой")
        self._policy_validator = validator

    def _validate_entry_policy(self):
        if self._policy_validator is not None:
            try:
                result = self._policy_validator()
                if result is False:
                    raise ValueError("Политика риска не подтверждена")
                if isinstance(result, dict) and (
                    self._policy_context is None or policy_context(result) != self._policy_context
                ):
                    raise ValueError("Подтверждённая политика риска изменилась")
            except Exception:
                raise LiveBlocked(
                    "Политика риска недоступна или повреждена; новые входы запрещены"
                ) from None

    @staticmethod
    def _summary(raw):
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else None
        except (ValueError, TypeError):
            return None

    def _limits(self, available, *, settle_flat=True):
        day = datetime.now(UTC).date().isoformat()
        flat_verified = not self._account["positions"] and not self._open_records()
        with self._db() as db:
            row = db.execute("SELECT payload FROM limits WHERE id=1").fetchone()
            state = (
                json.loads(row[0])
                if row
                else {
                    "day": day,
                    "start": str(available),
                    "peak": str(available),
                    "day_start": str(available),
                    "entries": 0,
                    "next_entry_ms": 0,
                }
            )
            state["peak"] = str(max(dec(state["peak"]), available))
            if state["day"] != day:
                state.update(day=day, day_start=str(available), entries=0, settled_entries=0)
            previous = dec(state.get("last_flat_balance", state["start"]))
            if (
                settle_flat
                and flat_verified
                and state["entries"] > state.get("settled_entries", 0)
                and available != previous
            ):
                state["losses"] = state.get("losses", 0) + 1 if available < previous else 0
                state["settled_entries"] = state["entries"]
            if flat_verified:
                state["last_flat_balance"] = str(available)
            db.execute("INSERT OR REPLACE INTO limits VALUES (1,?)", (json.dumps(state),))
        return state

    def _book_capital(self):
        try:
            margins = [dec(p["margin_quote"]) for p in self._account["positions"]]
            if any(m <= 0 for m in margins):
                raise ValueError
            book = dec(self._account["available"]) + sum(margins, Decimal(0))
            if margins:
                with self._db() as db:
                    saved = db.execute("SELECT payload FROM limits WHERE id=1").fetchone()
                if saved:
                    baseline = json.loads(saved[0])
                    book = min(book, dec(baseline.get("last_flat_balance", baseline["start"])))
            return book
        except (ValueError, KeyError, TypeError):
            raise LiveBlocked("Не удалось проверить занятую маржу счёта") from None

    def _open_limits(self, capital=None):
        self._require_fresh_account()
        available = self._book_capital() if capital is None else dec(capital)
        state = self._limits(available)
        capital = min(dec(state["start"]), self.config.risk.capital_limit)
        if available <= dec(state["peak"]) - capital * self.config.risk.max_drawdown_pct:
            raise LiveBlocked("Лимит просадки Walt достигнут")
        if (
            self.config.risk.daily_loss_pct > 0
            and available <= dec(state["day_start"]) - capital * self.config.risk.daily_loss_pct
        ):
            raise LiveBlocked("Дневной лимит убытка Walt достигнут")
        if (
            self.config.risk.max_entries_per_day > 0
            and state["entries"] >= self.config.risk.max_entries_per_day
        ):
            raise LiveBlocked("Дневной лимит реальных входов достигнут")
        if (
            self.config.risk.max_consecutive_losses > 0
            and state.get("losses", 0) >= self.config.risk.max_consecutive_losses
        ):
            raise LiveBlocked(
                "Достигнут лимит последовательных убыточных входов"
                + (" / закрытий без проверенного PnL" if state.get("unverified_closes") else "")
            )
        if state["next_entry_ms"] > millis():
            raise LiveBlocked("Пауза между реальными входами ещё действует")
        with self._db() as db:
            if db.execute(
                "SELECT 1 FROM actions WHERE state IN ('executing','uncertain','submitted') LIMIT 1"
            ).fetchone():
                raise LiveBlocked("Предыдущая заявка ещё не подтверждена сверкой с Walt")

    @staticmethod
    def _matches_open(position, stamp, summary):
        try:
            created = expiry_ms(position.get("created_at"))
            bound = summary.get("position_created_at")
            return (
                position.get("contract_id") == summary.get("contract_id")
                and (
                    expiry_ms(bound) == created
                    if bound
                    else stamp - 60_000 <= created <= stamp + 300_000
                )
                and position.get("side") == summary.get("side")
            )
        except (ValueError, TypeError):
            return False

    def _open_records(self):
        with self._db() as db:
            rows = list(
                db.execute(
                    "SELECT id,created_ms,summary FROM actions WHERE state='confirmed' "
                    "ORDER BY created_ms DESC"
                )
            )
        result = []
        for ident, stamp, raw in rows:
            data = self._summary(raw)
            if data is None:
                raise LiveBlocked("Журнал Walt повреждён; новые входы требуют сверки")
            if data.get("kind") == "open" and data.get("exposure_status") != "closed":
                result.append((ident, stamp, data))
        return result

    def _portfolio(self, symbol=None, *, read_prices=False):
        """Account for every existing position before allowing another contract.

        Positive unrealized PnL is never used to enlarge the capital budget.
        Unknown exposure and filled opens awaiting readback fail closed.
        """
        positions = self._account["positions"]
        if symbol is not None and any(p.get("contract_base_asset") == symbol for p in positions):
            raise LiveBlocked("По этому контракту уже есть открытая позиция")
        if len(positions) >= self.config.risk.max_positions:
            raise LiveBlocked(f"Достигнут лимит открытых позиций: {self.config.risk.max_positions}")
        records = self._open_records()
        for _, stamp, original in records:
            if not any(self._matches_open(p, stamp, original) for p in positions):
                raise LiveBlocked(
                    "Исполненное открытие ещё не сверено с позицией или закрытием Walt"
                )
        nominal, exposure_risk, unrealized_loss = Decimal(0), Decimal(0), Decimal(0)
        for p in positions:
            owned = next((r for r in records if self._matches_open(p, r[1], r[2])), None)
            if owned is None:
                raise LiveBlocked("На счёте есть несверенная чужая позиция; новые входы запрещены")
            original = owned[2]
            immutable_policy = recorded_position_policy(original)
            if immutable_policy is None:
                raise LiveBlocked(
                    "Политика открытой позиции не подтверждена; новые входы запрещены"
                )
            contract = self._contracts.get(p.get("contract_base_asset"))
            if contract is None or contract.get("contract_id") != p.get("contract_id"):
                raise LiveBlocked("Не проверены ограничения открытого контракта")
            quantity, entry, margin = map(
                dec, (p["value_base"], p["avg_entry_price"], p["margin_quote"])
            )
            if min(quantity, entry, margin) <= 0 or dec(p.get("leverage", 0)) != 1:
                raise LiveBlocked("Размер или плечо существующей позиции не прошли проверку")
            legs = p.get("auto_close") or {}
            if not isinstance(legs, dict) or any(
                not isinstance(legs.get(key), dict) for key in ("stop_loss", "take_profit")
            ):
                raise LiveBlocked("У открытой позиции нет проверенных SL/TP")
            stop = dec((legs.get("stop_loss") or {}).get("trigger_price_quote", 0))
            target = dec((legs.get("take_profit") or {}).get("trigger_price_quote", 0))
            if min(stop, target) <= 0:
                raise LiveBlocked("У открытой позиции нет проверенных SL/TP")
            mark = entry
            if read_prices:
                quote = self._latest_rate(p["contract_base_asset"], p.get("contract_id"))
                mark = dec(quote["rate"])
            sign = Decimal(1) if p["side"] == "long" else Decimal(-1)
            if not (stop < target if sign == 1 else target < stop):
                raise LiveBlocked("Некорректные защитные уровни открытой позиции")
            if read_prices and (
                mark <= 0 or not (stop < mark < target if sign == 1 else target < mark < stop)
            ):
                raise LiveBlocked("Цена открытой позиции достигла защиты; требуется сверка Walt")
            fee, slip = dec(contract["taker_fee_pct"]), dec(contract["price_slippage"])
            if not 0 <= fee < 1 or not 0 <= slip < 1:
                raise LiveBlocked("Некорректные издержки открытого контракта")
            funding = max(
                abs(dec(contract.get("funding_rate_hourly", 0))), self.config.risk.funding_hourly
            )
            stop_fill = stop * (1 - sign * slip)
            cost = (entry + stop_fill) * fee + entry * funding * Decimal(
                immutable_policy["risk"]["max_hold_minutes"]
            ) / 60
            measured = quantity * max(Decimal(0), (entry - stop_fill) * sign + cost)
            exposure_risk += max(measured, dec(original["estimated_risk"]))
            nominal += quantity * max(entry, mark)
            unrealized_loss += quantity * max(Decimal(0), (entry - mark) * sign)
        account_equity = max(Decimal(0), self._book_capital() - unrealized_loss)
        capital = min(account_equity, self.config.risk.capital_limit)
        ceiling = capital * self.config.risk.total_risk_pct
        with self._db() as db:
            stored = db.execute("SELECT payload FROM limits WHERE id=1").fetchone()
        if stored:
            limits = json.loads(stored[0])
            basis = min(dec(limits["start"]), self.config.risk.capital_limit)
            ceilings = [
                account_equity - dec(limits["peak"]) + basis * self.config.risk.max_drawdown_pct,
            ]
            if self.config.risk.daily_loss_pct > 0:
                ceilings.append(
                    account_equity
                    - dec(limits["day_start"])
                    + basis * self.config.risk.daily_loss_pct
                )
            ceiling = min(ceiling, *ceilings)
        return {
            "capital": account_equity,  # plan_open separately caps the configured allocation.
            "risk_left": ceiling - exposure_risk,
            "notional_left": capital * self.config.risk.max_notional_pct - nominal,
        }

    def _reconcile_exposure(self):
        """Keep reservations until an actual open or closed position is observed."""
        for ident, stamp, summary in self._open_records():
            matching = next(
                (p for p in self._account["positions"] if self._matches_open(p, stamp, summary)),
                None,
            )
            if matching is not None:
                if summary.get("position_created_at") == matching.get("created_at"):
                    continue
                summary.update(exposure_status="open", position_created_at=matching["created_at"])
            else:
                closed = self._read(
                    "perps_list_positions",
                    {"contractId": summary["contract_id"], "statuses": ["closed"]},
                )
                rows = closed.get("positions") if isinstance(closed, dict) else None
                if not isinstance(rows, list):
                    raise LiveBlocked("Не удалось сверить закрытые позиции Walt")
                if not any(self._matches_open(p, stamp, summary) for p in rows):
                    continue
                summary["exposure_status"] = "closed"
                # No documented per-position realized PnL field: count unknown
                # outcomes conservatively as losses, never net overlapping trades.
                state = self._limits(self._book_capital(), settle_flat=False)
                state["losses"] = state.get("losses", 0) + 1
                state["unverified_closes"] = state.get("unverified_closes", 0) + 1
                state["settled_entries"] = state["entries"]
                with self._db() as db:
                    db.execute("UPDATE limits SET payload=? WHERE id=1", (json.dumps(state),))
                    db.execute(
                        "UPDATE actions SET summary=? WHERE id=?", (json.dumps(summary), ident)
                    )
                continue
            with self._db() as db:
                db.execute("UPDATE actions SET summary=? WHERE id=?", (json.dumps(summary), ident))

    def _manage_positions(self):
        """Synchronous diagnostic helper; the scheduled loop uses the action queue."""
        context = self._inspection_context()
        metrics = {
            "stale": not context["account"]["updated_ms"]
            or millis() - context["account"]["updated_ms"] > 5000
        }
        results = [self._inspect_position(p, context) for p in context["account"]["positions"]]
        self._on_position_cycle(results, metrics, context)
        # Used only by explicit diagnostics/tests, never by the1s scheduler.
        while True:
            try:
                job = self._exit_jobs.get_nowait()
            except queue.Empty:
                break
            self._perform_queued_exit(job)

    def _publish_management(self):
        """Publish only after account and ledger reconciliation have both completed."""
        with self._db() as db:
            actions = list(
                db.execute("SELECT created_ms,state,summary FROM actions ORDER BY created_ms DESC")
            )
        openings, closed = {}, {}
        in_flight = False
        for stamp, state, raw in actions:
            row = self._summary(raw)
            if row is None:
                in_flight = True
                continue
            in_flight |= state in {"executing", "submitted", "uncertain"}
            if state != "confirmed":
                continue
            contract = row.get("contract_id")
            if row.get("kind") == "open" and row.get("exposure_status") != "closed":
                openings.setdefault(contract, {"opened_ms": stamp, "summary": row})
            elif row.get("kind") == "close":
                closed.setdefault(contract, stamp)
        context = {
            "account": copy.deepcopy(self._account),
            "openings": openings,
            "closed": closed,
            "in_flight": in_flight,
            "marks": copy.deepcopy(self._marks),
        }
        with self._management_lock:
            context["revision"] = self._management["revision"] + 1
            self._management = context

    def _inspection_context(self):
        with self._management_lock:
            context = copy.deepcopy(self._management)
        context.update(
            generation=self._generation,
            automatic=self._automatic,
            at_ms=millis(),
            max_hold_minutes=self.config.risk.max_hold_minutes,
        )
        return context

    @staticmethod
    def _inspect_position(position, context):
        """Pure inspection: no SDK, database or mutable service state in pool jobs."""
        contract = position.get("contract_id")
        result = {
            "symbol": position.get("contract_base_asset"),
            "contract_id": contract,
            "created_at": position.get("created_at"),
            "side": position.get("side"),
            "action": "none",
            "reason": "foreign_or_unreconciled",
        }
        own = context["openings"].get(contract)
        if not own or not LiveExecution._matches_open(position, own["opened_ms"], own["summary"]):
            return result
        if context["closed"].get(contract, 0) >= own["opened_ms"]:
            return {**result, "reason": "closed_awaiting_sync"}
        legs = position.get("auto_close") or {}
        try:
            protected = isinstance(legs, dict) and all(
                isinstance(legs.get(k), dict) and dec(legs[k].get("trigger_price_quote", 0)) > 0
                for k in ("stop_loss", "take_profit")
            )
        except (ValueError, TypeError):
            protected = False
        if not protected:
            return {**result, "action": "halt", "reason": "У позиции бота отсутствует SL/TP"}
        policy = recorded_position_policy(own["summary"])
        if policy is None:
            return {**result, "reason": "legacy_or_corrupt_position_policy"}
        held = max(0, context["at_ms"] - expiry_ms(position["created_at"]))
        mark_raw = context.get("marks", {}).get(contract)
        reference_raw = own["summary"].get("reference")
        side = position.get("side") or own["summary"].get("side")
        if mark_raw and reference_raw and side in {"long", "short"} and held >= 60_000:
            try:
                mark, reference = dec(mark_raw), dec(reference_raw)
            except (ValueError, TypeError):
                mark = reference = ZERO
            if mark > 0 and reference > 0:
                # A closed candle back at the entry level means the breakout
                # thesis no longer holds; do not wait for the hard stop.
                boundary = reference * (Decimal("0.998") if side == "long" else Decimal("1.002"))
                invalid = mark <= boundary if side == "long" else mark >= boundary
                if invalid:
                    return {
                        **result,
                        "held_ms": held,
                        "reason": "thesis_invalidated: цена вернулась к уровню входа",
                        "action": "close",
                    }
        return {
            **result,
            "held_ms": held,
            "reason": "protected",
            "action": "close" if held >= policy["risk"]["max_hold_minutes"] * 60_000 else "none",
        }

    def _on_position_cycle(self, results, metrics, context):
        generation = context["generation"]
        with self._management_lock:
            current_revision = self._management["revision"]
        if (
            not context["automatic"]
            or not self._automatic
            or generation != self._generation
            or metrics["stale"]
            or context.get("revision") != current_revision
        ):
            return
        for result in results:
            if result.get("action") == "halt":
                with self._lock:
                    if generation != self._generation or not self._automatic:
                        return
                    self._armed = self._automatic = False
                    self._generation += 1
                    self._pending.clear()
                    self._message = result["reason"] + ". Автоторговля остановлена."
                self._emit(
                    {"type": "live_halt", "symbol": result["symbol"], "reason": self._message}
                )
                return
            if result.get("action") != "close" or context["in_flight"]:
                continue
            key = (generation, result["contract_id"], result["created_at"])
            with self._exit_lock:
                if key in self._exit_keys or self._exit_retry_after.get(key, 0) > time.monotonic():
                    continue
                try:
                    self._exit_jobs.put_nowait({**result, "generation": generation, "key": key})
                    self._exit_keys.add(key)
                    self._emit(
                        {
                            "type": "live_exit_queued",
                            "symbol": result["symbol"],
                            "reason": result["reason"],
                        }
                    )
                except queue.Full:
                    break

    def _perform_queued_exit(self, job):
        preview = None
        try:
            if not self._automatic or job["generation"] != self._generation:
                return
            expected = {k: job[k] for k in ("contract_id", "created_at", "side")}
            preview = self.prepare_close(job["symbol"], expected_position=expected, automatic=True)
            self.execute(preview["id"], automatic=True, policy_generation=job["generation"])
        except (ValueError, RuntimeError, OSError, KeyError, TypeError):
            if preview is not None:
                self.cancel(preview["id"])
            with self._exit_lock:
                self._exit_retry_after[job["key"]] = time.monotonic() + 30
        finally:
            with self._exit_lock:
                self._exit_keys.discard(job["key"])
            self._exit_jobs.task_done()

    def on_signal(self, event):
        if (
            not self._automatic
            or event.get("type") != "signal"
            or event.get("setup_blockers") != []
            or event.get("filters_enabled") is not True
            or event.get("source_ready") is not True
        ):
            return
        signal = event.get("signal", {})
        if not isinstance(signal, dict) or not signal.get("symbol"):
            return
        if signal.get("manual_only") is True or signal.get("manual_ticket") is True:
            return
        key = (
            signal.get("symbol"),
            signal.get("interval"),
            signal.get("end_ms"),
            signal.get("side"),
        )
        with self._lock:
            if key in self._seen_signals:
                return
            if len(self._seen_order) == self._seen_order.maxlen:
                self._seen_signals.discard(self._seen_order[0])
            self._seen_order.append(key)
            self._seen_signals.add(key)
        try:
            queued_signal = copy.deepcopy(signal)
            metadata = make_decision_metadata(signal, event.get("decision_context"))
            if metadata:
                queued_signal["_decision_metadata"] = metadata
            self._signals.put_nowait((self._generation, queued_signal))
        except queue.Full:
            self._message = "Очередь сигналов занята; старые сигналы не исполняются"

    def enable_automatic(self, *, expected_generation=None):
        self.enable("ВКЛЮЧИТЬ WALT", expected_generation=expected_generation)
        if dec(self._account["available"]) <= 0:
            self.disable()
            raise LiveBlocked("На счёте агента нет доступных средств")
        with self._lock:
            if not self._armed:
                raise LiveBlocked("Запуск отменён")
            self._generation += 1
            self._automatic = True
            self._message = (
                "Автобот Walt включён. Анализ каждую секунду, "
                f"риск {self.config.risk.per_trade_pct * 100}%, плечо 1×; "
                f"максимум позиций: {self.config.risk.max_positions}."
            )
        self.start_monitor()
        if not self._auto_thread or not self._auto_thread.is_alive():

            def run():
                while not self._stop.is_set():
                    try:
                        exit_job = self._exit_jobs.get_nowait()
                    except queue.Empty:
                        exit_job = None
                    if exit_job is not None:
                        self._perform_queued_exit(exit_job)
                        continue
                    try:
                        generation, signal = self._signals.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    try:
                        if not self._automatic or generation != self._generation:
                            continue
                        if (
                            not 0
                            <= millis() - int(signal["end_ms"])
                            <= self.config.feed.max_signal_age_ms
                        ):
                            raise LiveBlocked("Сигнал устарел")
                        # A transient stale/disconnected Walt snapshot used to drop a
                        # perfectly valid signal. Wait briefly while it is still fresh.
                        deadline = int(signal["end_ms"]) + self.config.feed.max_signal_age_ms
                        while (
                            self._sync_snapshot().get("new_entries_paused")
                            and millis() < deadline - 1000
                            and not self._stop.is_set()
                        ):
                            self._stop.wait(0.2)
                        preview = self.prepare_open(
                            signal["symbol"],
                            signal["side"],
                            signal["stop"],
                            signal["target"],
                            signal_reference=signal["reference"],
                            signal_deadline_ms=int(signal["end_ms"])
                            + self.config.feed.max_signal_age_ms,
                            decision_metadata=signal.get("_decision_metadata"),
                        )
                        if millis() - int(signal["end_ms"]) > self.config.feed.max_signal_age_ms:
                            self.cancel(preview["id"])
                            raise LiveBlocked("Сигнал устарел во время проверки Walt")
                        if self._automatic and generation == self._generation:
                            self.execute(
                                preview["id"], automatic=True, policy_generation=generation
                            )
                        else:
                            self.cancel(preview["id"])
                    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
                        detail = str(exc)[:300]
                        error_class = type(exc).__name__
                        message = (
                            detail
                            if isinstance(exc, LiveBlocked)
                            else f"Не удалось проверить сигнал Walt ({error_class}: {detail})"
                        )
                        with self._lock:
                            self._message = message
                        event = {
                            "type": "live_signal_skipped",
                            "symbol": signal.get("symbol"),
                            "reason": message,
                            "error_class": error_class,
                            "error": detail,
                        }
                        self._log_skip(event)
                        self._emit(event)
                    finally:
                        self._signals.task_done()

            self._auto_thread = threading.Thread(target=run, daemon=True, name="walt-auto")
            self._auto_thread.start()
        return self.snapshot()

    def _read(self, name, arguments=None):
        reader = getattr(self.client, "read", None)
        read = reader or self.client.call
        for attempt in range(2):
            try:
                return read(name, arguments) if reader else read(name, arguments or {})
            except (WaltConnectionError, OSError, RuntimeError):
                if attempt:
                    raise
                time.sleep(0.3)

    def _latest_rate(self, symbol, contract_id=None):
        """Walt's latest-rate schema requires a numeric contractId, not a market string."""
        if contract_id is None:
            contract = self._contracts.get(symbol)
            contract_id = contract.get("contract_id") if contract else None
        if contract_id is None:
            raise LiveBlocked(f"Нет contractId Walt для {symbol}")
        return self._read("perps_latest_rate", {"contractId": contract_id})

    def _db(self):
        return sqlite3.connect(self.path, timeout=5)

    def _log_skip(self, event):
        row = {"at_ms": millis(), **event}
        try:
            with self.skip_log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(jsonable(row), ensure_ascii=False) + "\n")
        except (OSError, ValueError, TypeError):
            pass

    def _has_uncertain(self):
        with self._db() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM actions WHERE state IN ('executing','uncertain') LIMIT 1"
                ).fetchone()
            )

    def _record(self, ident, state, summary=None):
        if isinstance(summary, dict) and summary.get("kind") == "open":
            summary = copy.deepcopy(summary)
            summary.setdefault(
                "position_policy", capture_position_policy(self.config, self._policy_context)
            )
        with self._db() as db:
            if summary is None:
                db.execute("UPDATE actions SET state=? WHERE id=?", (state, ident))
            else:
                db.execute(
                    "INSERT INTO actions VALUES (?,?,?,?)",
                    (ident, millis(), state, json.dumps(jsonable(summary))),
                )

    def recovery_snapshot(self):
        with self._db() as db:
            rows = list(
                db.execute(
                    "SELECT id,created_ms,state,summary FROM actions "
                    "WHERE state IN ('executing','uncertain','submitted') "
                    "ORDER BY created_ms LIMIT 100"
                )
            )
        items = []
        for ident, stamp, state, raw in rows:
            summary = self._summary(raw)
            items.append(
                {
                    "id": ident,
                    "created_ms": stamp,
                    "state": state,
                    "kind": summary.get("kind") if summary else None,
                    "symbol": summary.get("symbol") if summary else None,
                    "order_id": summary.get("order_id") if summary else None,
                    "record_corrupt": summary is None,
                    "outcome": "still_unknown",
                }
            )
        return {
            "items": items,
            "remaining": len(items),
            "uncertain": self._has_uncertain(),
            "automatic_resume": False,
            "message": "Сверка читает Walt и не повторяет торговые операции",
        }

    def _recover_outcome(self, summary):
        order_id = summary.get("order_id")
        if isinstance(order_id, str | int) and not isinstance(order_id, bool) and order_id != "":
            result = self._read("perps_get_order", {"orderId": str(order_id)})
            order = result.get("order", result) if isinstance(result, dict) else None
            if not isinstance(order, dict):
                return None, "Ответ заявки не прошёл проверку"
            returned_id = order.get("id", order.get("order_id", order.get("orderId")))
            if returned_id is None or str(returned_id) != str(order_id):
                return None, "Идентификатор заявки не совпал"
            if order.get("contract_id") not in (None, summary.get("contract_id")):
                return None, "Контракт заявки не совпал"
            status = order.get("status")
            if status == "filled":
                return "confirmed", "Walt подтвердил исполнение заявки по её идентификатору"
            if status in {"failed", "rejected", "canceled", "cancelled"}:
                return "cancelled" if status in {
                    "canceled",
                    "cancelled",
                } else "failed", "Walt подтвердил отказ или отмену"
            return None, "Заявка ещё не получила подтверждённый конечный статус"
        contract = summary.get("contract_id")
        if contract is None:
            return None, "Нет идентификатора заявки и проверенного контракта"
        # Orders without an operation ID are evidence for display only. Similar
        # contract/side/amount/time cannot prove that this process placed an order.
        orders = self._read("perps_list_orders", {"contractId": contract, "limit": 50})
        if not isinstance(orders, dict) or not isinstance(orders.get("orders"), list):
            return None, "Не удалось прочитать список заявок"
        kind = summary.get("kind")
        statuses = ["closed"] if kind == "close" else ["open"]
        result = self._read("perps_list_positions", {"contractId": contract, "statuses": statuses})
        positions = result.get("positions") if isinstance(result, dict) else None
        if not isinstance(positions, list):
            return None, "Не удалось прочитать позиции"
        expected = summary.get("expected_position")
        if not isinstance(expected, dict):
            return None, "Без идентификатора заявки связь найденных позиций не доказана"
        matched = [p for p in positions if isinstance(p, dict) and self._same_position(p, expected)]
        if len(matched) != 1:
            return None, "Идентичность позиции не подтверждена"
        position = matched[0]
        if kind == "close" and dec(position.get("value_base", 0)) == dec(
            summary.get("quantity", 0)
        ):
            return "confirmed", "Закрытие именно этой позиции подтверждено чтением Walt"
        if kind == "protection":
            identity = self._protection_identity(position)
            if any(
                identity.get(key) != expected.get(key)
                for key in ("contract_id", "created_at", "side", "quantity", "entry", "margin")
            ):
                return None, "Размер или основа защиты позиции изменилась"
            if all(dec(identity[leg]) == dec(summary[leg]) for leg in ("stop", "target")):
                return "confirmed", "Зафиксированные защитные уровни подтверждены чтением Walt"
        return None, "Нет достаточных данных для подтверждения операции"

    def reconcile_uncertain(self):
        if not self._operation_lock.acquire(blocking=False):
            return {**self.recovery_snapshot(), "busy": True}
        try:
            outcomes = []
            with self._db() as db:
                rows = list(
                    db.execute(
                        "SELECT id,state,summary FROM actions "
                        "WHERE state IN ('executing','uncertain','submitted') "
                        "ORDER BY created_ms LIMIT 100"
                    )
                )
            for ident, previous, raw in rows:
                summary = self._summary(raw)
                state, message = (
                    None,
                    "Запись журнала повреждена; автоматическое восстановление запрещено",
                )
                if summary is not None:
                    try:
                        state, message = self._recover_outcome(summary)
                    except (ValueError, RuntimeError, OSError, KeyError, TypeError):
                        message = "Walt временно не подтвердил состояние операции"
                if state is not None:
                    with self._db() as db:
                        changed = db.execute(
                            "UPDATE actions SET state=? WHERE id=? AND state=?",
                            (state, ident, previous),
                        ).rowcount
                    if changed != 1:
                        state, message = None, "Журнал изменился во время сверки"
                outcomes.append(
                    {
                        "id": ident,
                        "outcome": "still_unknown"
                        if state is None
                        else "confirmed"
                        if state == "confirmed"
                        else "rejected",
                        "state": state or previous,
                        "message": message,
                    }
                )
            self._uncertain = self._has_uncertain()
            result = self.recovery_snapshot()
            result["outcomes"] = outcomes
            return result
        finally:
            self._operation_lock.release()

    def start_monitor(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._position_loop.start()

        def run():
            deadline = time.monotonic()
            failures = 0
            while not self._stop.is_set():
                if self.client.snapshot()["connected"]:
                    if self._operation_lock.acquire(blocking=False):
                        with self._management_lock:
                            self._account_sync.update(in_flight=True, status="syncing")
                        try:
                            self.refresh()
                            failures = 0
                            with self._management_lock:
                                self._account_sync.update(
                                    failures=0, backoff_seconds=0, status="ready"
                                )
                        except (
                            ValueError,
                            RuntimeError,
                            OSError,
                            KeyError,
                            TypeError,
                            sqlite3.Error,
                        ):
                            failures += 1
                            self._sync_retry_at = time.monotonic() + min(30, 2 ** min(failures, 5))
                            with self._management_lock:
                                self._account_sync.update(
                                    failures=failures,
                                    backoff_seconds=min(30, 2 ** min(failures, 5)),
                                    status="backoff",
                                )
                        finally:
                            with self._management_lock:
                                self._account_sync["in_flight"] = False
                            self._operation_lock.release()
                        if failures:
                            self._request_health_recovery()
                    else:
                        with self._management_lock:
                            self._account_sync["status"] = "execution_in_progress"
                elif self._automatic:
                    with self._management_lock:
                        self._account_sync.update(
                            status="disconnected",
                            last_error_class="WaltConnectionError",
                            last_error_code="disconnected",
                        )
                    self._message = (
                        "Соединение Walt потеряно. Новые входы ждут свежего чтения; "
                        "выставленные SL/TP сохранены в Walt."
                    )
                    self._request_health_recovery()
                delay = min(30, 2 ** min(failures, 5)) if failures else 1
                deadline += delay
                if deadline <= time.monotonic():
                    deadline = time.monotonic() + (delay if failures else 0.05)
                self._stop.wait(max(0, deadline - time.monotonic()))

        self._thread = threading.Thread(target=run, daemon=True, name="walt-account")
        self._thread.start()

    def _request_health_recovery(self):
        with self._management_lock:
            last = self._account_sync.get("last_success_ms") or self._monitor_started_ms
            code = self._account_sync.get("last_error_code")
        if millis() - last < 30_000 or time.monotonic() - self._last_recovery_at < 30:
            return False
        if code == "local_store_error":
            return False
        self._last_recovery_at = time.monotonic()
        recover = getattr(self.client, "recover_connection", None)
        status = "unsupported"
        if callable(recover):
            try:
                result = recover(read_only=True)
                if isinstance(result, dict):
                    status = str(result.get("status") or "unknown")
                    requested = result.get("started") is True
                else:
                    requested = result is True
                    status = "requested" if requested else "not_started"
            except (ValueError, RuntimeError, OSError, TypeError):
                status = "failed"
                requested = False
        else:
            requested = False
        with self._management_lock:
            self._account_sync.update(last_recovery_request_ms=millis(), recovery_status=status)
        return requested

    def refresh(self):
        started = time.perf_counter()
        with self._management_lock:
            self._account_sync.update(last_attempt_ms=millis(), in_flight=True, status="syncing")
        try:
            return self._refresh_readback()
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
            code = (
                "local_store_error"
                if isinstance(exc, sqlite3.Error)
                else "read_timeout_or_transport"
                if isinstance(exc, WaltConnectionError | OSError)
                else "invalid_or_unsettled_response"
            )
            with self._management_lock:
                self._account_sync.update(
                    failures=self._account_sync.get("failures", 0) + 1,
                    last_error_class=type(exc).__name__,
                    last_error_code=code,
                    status="backoff",
                )
            raise
        finally:
            with self._management_lock:
                self._account_sync.update(
                    in_flight=False,
                    last_duration_ms=round((time.perf_counter() - started) * 1000, 3),
                )

    def _refresh_readback(self):
        with self._operation_lock:
            started = time.perf_counter()
            before = self._read("perps_list_positions", {"statuses": ["open"]})
            first_received_ms = millis()
            balance = self._read("balance_get")
            positions = self._read("perps_list_positions", {"statuses": ["open"]})
            currency, amount = available_balance(balance)
            rows = positions.get("positions") if isinstance(positions, dict) else None
            earlier = before.get("positions") if isinstance(before, dict) else None
            if (
                not isinstance(rows, list)
                or not isinstance(earlier, list)
                or not all(isinstance(p, dict) for p in rows + earlier)
            ):
                raise LiveBlocked("Не удалось проверить позиции Walt")

            def exposure_fingerprint(items):
                keys = (
                    "contract_id",
                    "contract_base_asset",
                    "created_at",
                    "side",
                    "leverage",
                    "value_base",
                    "avg_entry_price",
                    "margin_quote",
                    "auto_close",
                )
                return sorted(
                    json.dumps({k: p.get(k) for k in keys}, sort_keys=True) for p in items
                )

            if exposure_fingerprint(earlier) != exposure_fingerprint(rows):
                raise LiveBlocked(
                    "Состав позиций изменился во время чтения баланса; ждём согласованный снимок"
                )
            if not self._contracts or time.monotonic() - self._contracts_at >= 600:
                contracts = self._read("perps_list_contracts")
                rows_contracts = contracts.get("contracts") if isinstance(contracts, dict) else None
                if not isinstance(rows_contracts, list):
                    raise LiveBlocked("Не удалось проверить контракты Walt")
                self._contracts = {
                    c["base_asset"]: c for c in rows_contracts if isinstance(c, dict)
                }
                self._contracts_at = time.monotonic()
            marks = {}
            for p in rows:
                symbol = p.get("contract_base_asset")
                if not isinstance(symbol, str) or not symbol:
                    continue
                try:
                    quote = self._latest_rate(symbol, p.get("contract_id"))
                    rate = dec(quote.get("rate")) if isinstance(quote, dict) else ZERO
                    if rate > 0:
                        marks[p.get("contract_id")] = str(rate)
                except (ValueError, TypeError, KeyError, OSError, RuntimeError):
                    continue
            self._marks = marks
            with self._lock:
                self._account = {
                    "available": str(amount),
                    "currency": currency,
                    "positions": rows,
                    "updated_ms": first_received_ms,
                }
                self._message = (
                    "Walt обновлён"
                    if not self._uncertain
                    else "Есть операция с неясным результатом. Повтор заблокирован."
                )
            with self._db() as db:
                submitted = list(
                    db.execute("SELECT id,summary FROM actions WHERE state='submitted'")
                )
            for ident, raw in submitted:
                summary = json.loads(raw)
                order_id = summary.get("order_id")
                if order_id is not None:
                    order_result = self._read("perps_get_order", {"orderId": str(order_id)})
                    order = (
                        order_result.get("order", order_result)
                        if isinstance(order_result, dict)
                        else {}
                    )
                    status = order.get("status")
                    if status in {"filled", "failed", "canceled"}:
                        self._record(ident, "confirmed" if status == "filled" else status)
                elif summary.get("kind") == "protection":
                    matching = [
                        p for p in rows if p.get("contract_id") == summary.get("contract_id")
                    ]
                    if matching:
                        auto = matching[0].get("auto_close", {})
                        checks = [("stop", "stop_loss"), ("target", "take_profit")]
                        if all(
                            summary.get(k) in (None, "")
                            or dec(auto.get(leg, {}).get("trigger_price_quote", "0"))
                            == dec(summary[k])
                            for k, leg in checks
                        ):
                            self._record(ident, "confirmed")
            self._reconcile_exposure()
            self._publish_management()
            with self._management_lock:
                self._account_sync.update(
                    last_success_ms=millis(),
                    account_read_ms=first_received_ms,
                    last_duration_ms=round((time.perf_counter() - started) * 1000, 3),
                    failures=0,
                    backoff_seconds=0,
                    status="ready",
                    last_error_class=None,
                    last_error_code=None,
                )
            self._sync_retry_at = 0.0
        return self.snapshot()

    def entry_blocker(self):
        """Explain a certain sizing blocker without pretending a signal has passed."""
        sync = self._sync_snapshot()
        if sync.get("last_duration_ms") is not None and sync["last_duration_ms"] > 5000:
            return "Новые входы ждут быстрого чтения Walt: снимок собирался дольше 5 секунд"
        if sync.get("age_ms") is not None and sync["age_ms"] > 5000:
            return "Новые входы ждут свежего согласованного снимка Walt"
        if sync.get("failures") or sync.get("status") == "disconnected":
            return "Новые входы ожидают успешного чтения Walt: " + str(
                sync.get("last_error_code") or "read_unhealthy"
            )
        if self._account["available"] is None or not self._contracts:
            return ""
        try:
            portfolio = self._portfolio()
        except (ValueError, KeyError, TypeError) as exc:
            return (
                str(exc)
                if isinstance(exc, LiveBlocked)
                else "Не проверена открытая экспозиция Walt"
            )
        ceiling = min(
            portfolio["notional_left"],
            dec(self._account["available"]) - self.config.risk.reserve_quote,
        )
        if portfolio["risk_left"] <= 0:
            return "Общий риск открытых позиций достиг лимита"
        active = [
            c
            for c in self._contracts.values()
            if c.get("is_active") is True and c.get("venue_status") == "active"
        ]
        if active:
            minimum = min(dec(c["min_size_quote"]) for c in active)
            if ceiling < minimum:
                return (
                    f"Входы заблокированы: лимит суммы {ceiling.normalize()} "
                    f"ниже минимальной маржи Walt {minimum.normalize()}. "
                    "Размер сделки автоматически не увеличивается."
                )
        return ""

    def snapshot(self):
        with self._lock:
            pending = [
                copy.deepcopy(p["public"])
                for p in self._pending.values()
                if p["public"]["expires_ms"] > millis()
            ]
            account, armed, message = copy.deepcopy(self._account), self._armed, self._message
        with self._db() as db:
            history = [
                {
                    "id": i,
                    "created_ms": at,
                    "state": state,
                    **(self._summary(summary) or {"record_corrupt": True}),
                }
                for i, at, state, summary in db.execute(
                    "SELECT id,created_ms,state,summary FROM actions "
                    "ORDER BY created_ms DESC LIMIT 30"
                )
            ]
        return {
            "connection": self.client.snapshot(),
            "enabled": armed,
            "automatic": self._automatic,
            "approval_mode": "automatic_risk_policy" if self._automatic else "per_operation",
            "uncertain": self._uncertain,
            "account": account,
            "pending": pending,
            "history": history,
            "message": message,
            "capital_limit": str(self.config.risk.capital_limit),
            "risk_policy": jsonable(self.config.risk),
            "policy_context": copy.deepcopy(self._policy_context),
            "account_identity": {"verified": False, "id": None, "source": "not_available"},
            "ownership_scope": "local_executor",
            "leverage_limit": 1,
            "per_trade_pct": str(self.config.risk.per_trade_pct),
            "max_positions": self.config.risk.max_positions,
            "strategy_mode": self.config.strategy.mode,
            "analysis_interval_seconds": 1,
            "position_processing": self._position_loop.snapshot(),
            "account_sync": self._sync_snapshot(),
            "entry_blocker": self.entry_blocker(),
        }

    def enable(self, acknowledgement, *, expected_generation=None):
        generation = self._generation if expected_generation is None else expected_generation
        if generation != self._generation:
            raise LiveBlocked("Разрешение отменено во время подключения")
        if acknowledgement != "ВКЛЮЧИТЬ WALT":
            raise LiveBlocked("Для включения введите ВКЛЮЧИТЬ WALT")
        connection = self.client.snapshot()
        if not connection["connected"] or not connection["trading_scope"]:
            raise LiveBlocked("Нужно подключение Walt с торговым разрешением")
        if self._uncertain:
            raise LiveBlocked("Сначала требуется проверка операции с неясным результатом")
        with self._lock:
            if self._execution_owner is None:
                try:
                    self._execution_owner = ProcessLock(self.path.with_suffix(".lock"))
                except (OSError, RuntimeError):
                    raise LiveBlocked(
                        "Реальным счётом уже управляет другая копия приложения"
                    ) from None
            self._uncertain = self._has_uncertain()
            if self._uncertain:
                raise LiveBlocked("Требуется сверка предыдущей операции Walt")
        self.refresh()
        with self._lock:
            if generation != self._generation:
                raise LiveBlocked("Разрешение отменено во время проверки")
            self._armed = True
            self._message = (
                "Предпросмотр реальных операций разрешён. Каждая заявка требует подтверждения."
            )
        return self.snapshot()

    def disable(self):
        with self._lock:
            self._armed = False
            self._automatic = False
            self._generation += 1
            self._pending.clear()
            self._message = "Реальные операции отключены; позиции Walt не изменены"
        with self._exit_lock:
            self._exit_keys.clear()
            self._exit_retry_after.clear()
            while True:
                try:
                    self._exit_jobs.get_nowait()
                except queue.Empty:
                    break
                self._exit_jobs.task_done()
        return self.snapshot()

    def setup_account(self):
        if not self.client.snapshot()["trading_scope"]:
            raise LiveBlocked("Нужно торговое разрешение")
        result = self.client.call("perps_readiness")
        return {"ok": bool(result.get("ok")), "issues": result.get("issues", [])}

    def _guard(self):
        if not self._armed or self._uncertain or not self.client.snapshot()["trading_scope"]:
            raise LiveBlocked("Реальные операции отключены")
        if any(p["public"]["expires_ms"] > millis() for p in self._pending.values()):
            raise LiveBlocked("Сначала подтвердите или отмените текущий предпросмотр")

    def _prepared(self, kind, symbol, args, result, summary, *, generation=None):
        if (
            not isinstance(result, dict)
            or result.get("ok") is not True
            or not result.get("confirmationToken")
        ):
            raise LiveBlocked("Walt не подтвердил предпросмотр. Проверьте ограничения счёта.")
        expiration = min(
            expiry_ms(result.get("expiresAt")),
            millis() + 85_000,
            summary.get("signal_deadline_ms", millis() + 85_000),
        )
        if expiration <= millis():
            raise LiveBlocked("Предпросмотр Walt уже истёк")
        ident = secrets.token_hex(8)
        public = {
            "id": ident,
            "kind": kind,
            "symbol": symbol,
            "contract_id": args.get("contractId"),
            "expires_ms": expiration,
            **summary,
            "warnings": result.get("warnings", []),
            "risk": result.get("risk", {}),
        }
        token = str(result["confirmationToken"])

        def clean(value):
            if isinstance(value, str):
                return value.replace(token, "<скрыто>")
            if isinstance(value, dict):
                return {
                    k: clean(v)
                    for k, v in value.items()
                    if k
                    not in {"confirmationToken", "access_token", "refresh_token", "client_secret"}
                }
            if isinstance(value, list):
                return [clean(v) for v in value]
            return value

        public = clean(public)
        # Remote token stays only in private process memory, not UI, Telegram or SQLite.
        with self._lock:
            if not self._armed or (generation is not None and generation != self._generation):
                raise LiveBlocked("Операции отключены во время предпросмотра")
            self._pending[ident] = {
                "public": public,
                "token": result["confirmationToken"],
                "args": args,
            }
        self._record(ident, "prepared", public)
        self._emit({"type": "live_preview", "preview": public})
        return public

    def prepare_open(
        self,
        symbol,
        side,
        stop=None,
        target=None,
        requested_amount=None,
        *,
        signal_reference=None,
        manual_only=False,
        idea_id=None,
        manual_deadline_ms=None,
        manual_validator=None,
        signal_deadline_ms=None,
        manual_ticket=False,
        decision_metadata=None,
        protection_intent=None,
    ):
        manual_override = manual_ticket is True and requested_amount not in (None, "")
        self._validate_entry_policy()
        generation = self._generation
        if manual_only:
            if (
                type(manual_deadline_ms) is not int
                or manual_deadline_ms <= millis()
                or not callable(manual_validator)
            ):
                raise LiveBlocked("Ручной идее нужны свежая свеча и срок подтверждения")
            manual_validator()
        deadline = manual_deadline_ms if manual_only else signal_deadline_ms
        if deadline is not None and (type(deadline) is not int or deadline <= millis()):
            raise LiveBlocked("Сигнал устарел до предпросмотра")
        self._guard()
        if self._automatic and not manual_override and time.monotonic() < self._sync_retry_at:
            raise LiveBlocked("Walt временно недоступен; новые входы ждут повторного чтения")
        self.refresh()
        with self._operation_lock:
            self._guard()
            contract = self._contracts.get(symbol)
            if contract is None:
                raise LiveBlocked("Контракт Walt не найден")
            if manual_override:
                self._require_fresh_account()
                self._require_settled_operations()
                portfolio = {}
            else:
                self._open_limits()
                portfolio = self._portfolio(symbol, read_prices=True)
                self._open_limits(portfolio["capital"])
            orders = self._read(
                "perps_list_orders",
                {
                    "contractId": contract["contract_id"],
                    "statuses": ["pending", "processing", "partially_filled"],
                },
            )
            if not isinstance(orders, dict) or not isinstance(orders.get("orders"), list):
                raise LiveBlocked("Не удалось проверить ожидающие заявки")
            if orders["orders"] and not manual_override:
                raise LiveBlocked("По контракту уже есть ожидающая заявка")
            rate = self._latest_rate(symbol, contract["contract_id"])
            if (
                signal_reference is not None
                and abs(dec(rate["rate"]) / dec(signal_reference) - 1) * 10000
                > self.config.risk.max_entry_deviation_bps
            ):
                raise LiveBlocked("Цена Walt отличается от цены сигнала сверх лимита")
            if protection_intent is not None:
                if stop not in (None, "") or target not in (None, ""):
                    raise LiveBlocked("Нельзя смешивать цены SL/TP и проценты от маржи")
                plan = plan_margin_roi_open(
                    contract,
                    side,
                    rate["rate"],
                    self._account["available"],
                    self._opening_risk(manual_only or manual_ticket),
                    protection_intent,
                    requested_amount=requested_amount,
                    manual=manual_override,
                    quote_currency=self._account["currency"],
                    **portfolio,
                )
                stop, target = plan["stop"], plan["target"]
            else:
                plan = plan_open(
                    contract,
                    side,
                    rate["rate"],
                    stop,
                    target,
                    self._account["available"],
                    self._opening_risk(manual_only or manual_ticket),
                    requested_amount=requested_amount,
                    manual=manual_override,
                    **portfolio,
                )
            args = {
                "contractId": contract["contract_id"],
                "side": side,
                "type": "market",
                "leverage": 1,
                "amount": plan["amount"],
                "price": str(rate["rate"]),
                "autoClose": {
                    "takeProfit": {"priceQuote": str(target)},
                    "stopLoss": {"priceQuote": str(stop)},
                },
            }
            self._require_fresh_account()
            preview = self.client.call("perps_prepare_order_place", args)
            summary = {"side": side, **plan, "manual_only": bool(manual_only), "idea_id": idea_id}
            summary["quote_currency"] = self._account["currency"]
            summary["position_policy"] = capture_position_policy(self.config, self._policy_context)
            if self._policy_context is not None:
                summary["policy_context"] = copy.deepcopy(self._policy_context)
            if isinstance(decision_metadata, dict):
                metadata = make_decision_metadata(
                    decision_metadata.get("signal"), decision_metadata.get("decision_context")
                )
                captured = metadata.get("signal", {})
                try:
                    matches = (
                        captured.get("symbol") == symbol
                        and captured.get("side") == side
                        and dec(captured.get("stop")) == dec(stop)
                        and dec(captured.get("target")) == dec(target)
                    )
                except (ValueError, TypeError):
                    matches = False
                if matches:
                    summary.update(metadata)
            if manual_ticket:
                summary["manual_ticket"] = True
            if requested_amount not in (None, ""):
                summary["requested_amount"] = str(requested_amount)
            if deadline is not None:
                summary["signal_deadline_ms"] = deadline
            public = self._prepared(
                "open",
                symbol,
                args,
                preview,
                summary,
                generation=generation,
            )
            if manual_only:
                with self._lock:
                    self._pending[public["id"]]["manual_validator"] = manual_validator
            return public

    def _opening_risk(self, manual):
        if not manual:
            return self.config.risk
        from dataclasses import replace

        return replace(self.config.risk, per_trade_pct=self.config.risk.manual_per_trade_pct)

    @staticmethod
    def _same_position(position, expected):
        try:
            return (
                position.get("contract_id") == expected.get("contract_id")
                and position.get("side") == expected.get("side")
                and expiry_ms(position.get("created_at")) == expiry_ms(expected.get("created_at"))
            )
        except (ValueError, TypeError):
            return False

    def _sync_snapshot(self):
        with self._management_lock:
            result = copy.deepcopy(self._account_sync)
        read_ms = result.get("account_read_ms")
        if read_ms is None:
            read_ms = self._account.get("updated_ms")
        result["age_ms"] = None if read_ms is None else max(0, millis() - read_ms)
        result["new_entries_paused"] = (
            read_ms is None
            or result["age_ms"] > 5000
            or (result.get("last_duration_ms") is not None and result["last_duration_ms"] > 5000)
            or result.get("failures", 0) > 0
            or result.get("status") == "disconnected"
        )
        return result

    def _require_fresh_account(self):
        if self._sync_snapshot().get("new_entries_paused"):
            raise LiveBlocked(
                "Данные счёта Walt устарели или обновление задержано; новые входы на паузе"
            )

    def _require_settled_operations(self):
        with self._db() as db:
            if db.execute(
                "SELECT 1 FROM actions WHERE state IN ('executing','submitted','uncertain') LIMIT 1"
            ).fetchone():
                raise LiveBlocked(
                    "Предыдущая операция ещё не сверена; автоматическое закрытие ждёт"
                )

    def prepare_close(
        self,
        symbol,
        *,
        expected_position=None,
        automatic=False,
        manual_ticket=False,
        signal_deadline_ms=None,
    ):
        generation = self._generation
        self._guard()
        self.refresh()
        with self._operation_lock:
            self._guard()
            if automatic:
                self._require_settled_operations()
            positions = [
                p for p in self._account["positions"] if p.get("contract_base_asset") == symbol
            ]
            if len(positions) != 1:
                raise LiveBlocked("Открытая позиция Walt не найдена")
            p = positions[0]
            if expected_position is not None and not self._same_position(p, expected_position):
                raise LiveBlocked("Позиция изменилась после постановки закрытия в очередь")
            identity = {k: p.get(k) for k in ("contract_id", "created_at", "side")}
            if not self._same_position(p, identity):
                raise LiveBlocked("Не удалось проверить идентичность позиции перед закрытием")
            args = {"contractId": p["contract_id"]}
            preview = self.client.call("perps_prepare_position_close", args)
            return self._prepared(
                "close",
                symbol,
                args,
                preview,
                {
                    "side": p["side"],
                    "quantity": p["value_base"],
                    "margin": p["margin_quote"],
                    "expected_position": identity,
                    **({"manual_ticket": True} if manual_ticket else {}),
                    **(
                        {"signal_deadline_ms": signal_deadline_ms}
                        if signal_deadline_ms is not None
                        else {}
                    ),
                },
                generation=generation,
            )

    @staticmethod
    def _protection_identity(position):
        auto = position.get("auto_close") or {}
        if not isinstance(auto, dict):
            raise LiveBlocked("Не удалось проверить защиту позиции")
        stop, target = auto.get("stop_loss") or {}, auto.get("take_profit") or {}
        if not isinstance(stop, dict) or not isinstance(target, dict):
            raise LiveBlocked("Не удалось проверить защиту позиции")

        def normalized(value):
            return format(dec(value).normalize(), "f") if value not in (None, "") else None

        return {
            **{key: position.get(key) for key in ("contract_id", "created_at", "side")},
            "quantity": normalized(position.get("value_base")),
            "entry": normalized(position.get("avg_entry_price")),
            "margin": normalized(position.get("margin_quote")),
            "stop": normalized(stop.get("trigger_price_quote")),
            "target": normalized(target.get("trigger_price_quote")),
        }

    def _protection_plan(self, position, stop, target):
        symbol = position.get("contract_base_asset")
        contract = self._contracts.get(symbol)
        if contract is None or contract.get("contract_id") != position.get("contract_id"):
            raise LiveBlocked("Ограничения контракта ещё не проверены")
        if position.get("side") not in {"long", "short"}:
            raise LiveBlocked("Не удалось проверить сторону позиции")
        original = self._protection_identity(position)
        if (
            stop in (None, "")
            and original["stop"] is None
            or target in (None, "")
            and original["target"] is None
        ):
            raise LiveBlocked("У позиции отсутствует защита. Укажите оба уровня SL и TP")
        effective_stop = dec(stop if stop not in (None, "") else original["stop"])
        effective_target = dec(target if target not in (None, "") else original["target"])
        reference = dec(self._latest_rate(symbol, contract["contract_id"])["rate"])
        long = position["side"] == "long"
        if min(effective_stop, effective_target, reference) <= 0 or not (
            effective_stop < reference < effective_target
            if long
            else effective_target < reference < effective_stop
        ):
            raise LiveBlocked("SL и TP должны находиться с нужных сторон текущей цены")
        quantity, entry = dec(position["value_base"]), dec(position["avg_entry_price"])
        if min(quantity, entry) <= 0:
            raise LiveBlocked("Некорректный размер открытой позиции")
        sign = Decimal(1) if long else Decimal(-1)
        fee, slip = dec(contract["taker_fee_pct"]), dec(contract["price_slippage"])
        funding = max(
            abs(dec(contract.get("funding_rate_hourly", 0))), self.config.risk.funding_hourly
        )
        carry = entry * funding * Decimal(self._position_hold_minutes(position)) / 60

        def risk_at(level):
            exit_price = level * (1 - sign * slip)
            return quantity * max(
                Decimal(0), (entry - exit_price) * sign + (entry + exit_price) * fee + carry
            )

        risk = risk_at(effective_stop)
        ceiling = (
            risk_at(dec(original["stop"]))
            if original["stop"] is not None
            else min(self._book_capital(), self.config.risk.capital_limit)
            * self.config.risk.manual_per_trade_pct
        )
        if risk > ceiling:
            raise LiveBlocked("Новый стоп увеличивает риск позиции; выберите более близкий SL")
        exit_target = effective_target * (1 - sign * slip)
        reward = quantity * ((exit_target - entry) * sign - (entry + exit_target) * fee - carry)
        if reward <= 0 or reward < risk * self.config.risk.min_net_reward_risk:
            raise LiveBlocked("Новый TP не покрывает риск и издержки позиции")
        return {
            "side": position["side"],
            "quantity": str(quantity),
            "reference": str(reference),
            "amount": position.get("margin_quote"),
            "estimated_risk": str(risk),
            "risk_budget": str(ceiling),
            "stop": str(effective_stop),
            "target": str(effective_target),
            "expected_position": original,
        }

    def _position_hold_minutes(self, position):
        for _, stamp, summary in self._open_records():
            if self._matches_open(position, stamp, summary):
                policy = recorded_position_policy(summary)
                if policy is not None:
                    return policy["risk"]["max_hold_minutes"]
        return self.config.risk.max_hold_minutes

    def prepare_protection(
        self,
        symbol,
        stop=None,
        target=None,
        *,
        manual_ticket=False,
        signal_deadline_ms=None,
        protection_intent=None,
    ):
        generation = self._generation
        self._guard()
        self.refresh()
        with self._operation_lock:
            self._guard()
            positions = [
                p for p in self._account["positions"] if p.get("contract_base_asset") == symbol
            ]
            if len(positions) != 1:
                raise LiveBlocked("Открытая позиция Walt не найдена")
            conversion = None
            if protection_intent is not None:
                if stop not in (None, "") or target not in (None, ""):
                    raise LiveBlocked("Нельзя смешивать цены SL/TP и проценты от маржи")
                position = positions[0]
                contract = self._contracts.get(symbol)
                if contract is None:
                    raise LiveBlocked("Не проверены ограничения контракта Walt")
                legs = self._protection_identity(position)
                conversion = convert_margin_roi(
                    position["side"],
                    position["avg_entry_price"],
                    position["value_base"],
                    position["margin_quote"],
                    protection_intent,
                    quote_currency=self._account["currency"],
                    estimated=False,
                    fee_rate=contract["taker_fee_pct"],
                    slippage=contract["price_slippage"],
                    funding_hourly=max(
                        abs(dec(contract.get("funding_rate_hourly", 0))),
                        self.config.risk.funding_hourly,
                    ),
                    hold_minutes=self._position_hold_minutes(position),
                    existing_stop=legs["stop"],
                    existing_target=legs["target"],
                    entry_fee_included_in_margin=None,
                )
                stop = conversion["stop_price"] if conversion["stop_pct"] is not None else None
                target = (
                    conversion["target_price"] if conversion["target_pct"] is not None else None
                )
            args = {"contractId": positions[0]["contract_id"]}
            if stop not in (None, ""):
                if dec(stop) <= 0:
                    raise LiveBlocked("SL должен быть положительным")
                args["stopLoss"] = {"action": "set", "priceQuote": str(stop)}
            if target not in (None, ""):
                if dec(target) <= 0:
                    raise LiveBlocked("TP должен быть положительным")
                args["takeProfit"] = {"action": "set", "priceQuote": str(target)}
            if len(args) == 1:
                raise LiveBlocked("Укажите хотя бы один защитный уровень")
            summary = self._protection_plan(positions[0], stop, target)
            if conversion is not None:
                summary["protection"] = conversion
            summary["quote_currency"] = self._account["currency"]
            if manual_ticket:
                summary["manual_ticket"] = True
            if signal_deadline_ms is not None:
                summary["signal_deadline_ms"] = signal_deadline_ms
            preview = self.client.call("perps_prepare_auto_close_set", args)
            return self._prepared(
                "protection", symbol, args, preview, summary, generation=generation
            )

    def cancel(self, ident):
        with self._lock:
            if ident in self._pending:
                self._pending.pop(ident)
                self._record(ident, "cancelled")
        return {"ok": True}

    def execute(
        self,
        ident,
        *,
        automatic=False,
        policy_generation=None,
        manual_approval=False,
        ticket_approval=False,
    ):
        execution_generation = self._generation
        self.refresh()
        with self._operation_lock:
            with self._lock:
                if not self._armed or self._uncertain:
                    raise LiveBlocked("Реальные операции отключены")
                if automatic and (not self._automatic or policy_generation != self._generation):
                    raise LiveBlocked("Автоматический режим выключен")
                candidate = self._pending.get(str(ident))
                if (
                    candidate
                    and candidate["public"].get("manual_ticket")
                    and (automatic or not ticket_approval)
                ):
                    raise LiveBlocked(
                        "Заявку терминала нужно подтвердить в её отдельном предпросмотре"
                    )
                if (
                    candidate
                    and candidate["public"].get("manual_only")
                    and (automatic or not manual_approval)
                ):
                    raise LiveBlocked("Рискованная идея исполняется только по нажатию владельца")
                pending = self._pending.pop(str(ident), None)
                if pending is None:
                    raise LiveBlocked(
                        "Предпросмотр использован, отменён или недоступен после перезапуска"
                    )
                if pending["public"]["expires_ms"] <= millis():
                    self._record(ident, "expired")
                    raise LiveBlocked("Предпросмотр истёк. Нужен новый расчёт")
            if pending["public"]["kind"] == "open":
                self._validate_entry_policy()
                if pending["public"].get("policy_context") != self._policy_context:
                    self._record(ident, "policy_changed")
                    raise LiveBlocked("Политика риска изменилась; нужен новый предпросмотр")
                manual_override = pending["public"].get("manual_limits_override") is True
                if manual_override:
                    if not (
                        pending["public"].get("manual_ticket") is True
                        and ticket_approval
                        and not automatic
                        and pending["public"].get("requested_amount") not in (None, "")
                    ):
                        raise LiveBlocked("Ручную сумму нужно подтвердить в её предпросмотре")
                    self._require_fresh_account()
                    self._require_settled_operations()
                    portfolio = {}
                else:
                    self._open_limits()
                    portfolio = self._portfolio(pending["public"]["symbol"], read_prices=True)
                    self._open_limits(portfolio["capital"])
                latest = self._latest_rate(pending["public"]["symbol"])
                if (
                    abs(dec(latest["rate"]) / dec(pending["args"]["price"]) - 1) * 10000
                    > self.config.risk.max_entry_deviation_bps
                ):
                    self._record(ident, "price_changed")
                    raise LiveBlocked("Цена изменилась. Нужен новый предпросмотр")
                opening_risk = self._opening_risk(
                    pending["public"].get("manual_only", False)
                    or pending["public"].get("manual_ticket", False)
                )
                if pending["public"].get("protection", {}).get("mode") == "margin_roi_percent":
                    fresh_plan = validate_frozen_roi_open(
                        self._contracts[pending["public"]["symbol"]],
                        pending["args"]["side"],
                        latest["rate"],
                        self._account["available"],
                        opening_risk,
                        pending["public"],
                        quote_currency=self._account["currency"],
                        manual=manual_override,
                        **portfolio,
                    )
                else:
                    fresh_plan = plan_open(
                        self._contracts[pending["public"]["symbol"]],
                        pending["args"]["side"],
                        latest["rate"],
                        pending["public"]["stop"],
                        pending["public"]["target"],
                        self._account["available"],
                        opening_risk,
                        requested_amount=pending["public"].get("requested_amount"),
                        manual=manual_override,
                        **portfolio,
                    )
                if dec(pending["args"]["amount"]) > dec(fresh_plan["amount"]):
                    self._record(ident, "risk_changed")
                    raise LiveBlocked("Допустимый размер изменился. Нужен новый предпросмотр")
            elif pending["public"]["kind"] == "close":
                if automatic:
                    self._require_settled_operations()
                expected = pending["public"].get("expected_position")
                if not expected or not any(
                    self._same_position(p, expected)
                    and dec(p.get("value_base")) == dec(pending["public"]["quantity"])
                    for p in self._account["positions"]
                ):
                    self._record(ident, "position_changed")
                    raise LiveBlocked("Позиция изменилась после предпросмотра закрытия")
            elif pending["public"]["kind"] == "protection":
                expected = pending["public"].get("expected_position")
                matching = [
                    p for p in self._account["positions"] if self._same_position(p, expected or {})
                ]
                if len(matching) != 1 or self._protection_identity(matching[0]) != expected:
                    self._record(ident, "position_changed")
                    raise LiveBlocked("Позиция или её защита изменились; нужен новый предпросмотр")
                self._protection_plan(
                    matching[0], pending["public"]["stop"], pending["public"]["target"]
                )
            if pending["public"].get("manual_only"):
                validator = pending.get("manual_validator")
                if not callable(validator):
                    raise LiveBlocked("Не удалось повторно проверить источник ручной идеи")
                # Never wait on the scanner while holding its listener's shared lock.
                try:
                    validator()
                except Exception:
                    self._record(ident, "source_changed")
                    raise
            if pending["public"]["kind"] == "open":
                # SDK reads and manual-source validation can take time. Recheck the
                # approved context after all of them, before the final Stop/generation
                # fence and durable executing intent. Do not hold _lock during I/O.
                self._validate_entry_policy()
                if pending["public"]["expires_ms"] <= millis():
                    self._record(ident, "expired")
                    raise LiveBlocked("Предпросмотр истёк во время сверки; нужен новый анализ")
                self._require_fresh_account()
            with self._lock:
                if (
                    not self._armed
                    or execution_generation != self._generation
                    or (
                        automatic and (not self._automatic or policy_generation != self._generation)
                    )
                ):
                    self._record(ident, "cancelled")
                    raise LiveBlocked("Операции отключены")
                if pending["public"]["expires_ms"] <= millis():
                    self._record(ident, "expired")
                    raise LiveBlocked("Предпросмотр истёк во время сверки; нужен новый анализ")
                self._record(ident, "executing")
                if pending["public"]["kind"] == "open" and not manual_override:
                    state = self._limits(portfolio["capital"])
                    state["entries"] += 1
                    state["next_entry_ms"] = millis() + self.config.risk.cooldown_seconds * 1000
                    with self._db() as db:
                        db.execute("UPDATE limits SET payload=? WHERE id=1", (json.dumps(state),))
            try:
                result = self.client.call(
                    "perps_execute_operation", {"confirmationToken": pending["token"]}
                )
                if isinstance(result, bool) or result is None:
                    raise WaltConnectionError("Неясный результат исполнения")
                if isinstance(result, dict):
                    if result.get("ok") is False:
                        raise WaltConnectionError("Walt отклонил операцию")
                    order = result.get("order", {})
                    order_id = result.get("order_id", result.get("orderId", result.get("id")))
                    if order_id is None and isinstance(order, dict):
                        order_id = order.get("id", order.get("order_id"))
                else:
                    # Walt guide: a position-close result can be the closing order's ID itself.
                    order_id = result if isinstance(result, str | int) else None
                if pending["public"]["kind"] in {"open", "close"} and not isinstance(
                    order_id, str | int
                ):
                    raise WaltConnectionError("Нет идентификатора заявки для сверки")
                if isinstance(order_id, bool) or order_id == "":
                    raise WaltConnectionError("Некорректный идентификатор заявки")
                summary = {
                    **pending["public"],
                    "order_id": order_id,
                    "contract_id": pending["args"]["contractId"],
                }
                with self._db() as db:
                    db.execute(
                        "UPDATE actions SET state='submitted',summary=? WHERE id=?",
                        (json.dumps(jsonable(summary)), ident),
                    )
                self._emit(
                    {"type": "live_submitted", "id": ident, "symbol": pending["public"]["symbol"]}
                )
            except Exception:
                self._record(ident, "uncertain")
                self._uncertain = True
                self._armed = False
                self._automatic = False
                self._emit(
                    {"type": "live_halt", "reason": "Неясный результат заявки; повтор запрещён"}
                )
                raise LiveBlocked(
                    "Результат операции неясен. Повтор запрещён; проверьте позиции и заявки Walt."
                ) from None
        self.refresh()
        return {
            "ok": True,
            "message": "Запрос принят Walt. Проверьте исполнение в позициях и заявках.",
        }

    def shutdown(self):
        self.disable()
        self._stop.set()
        self._position_loop.stop()
        if self._execution_owner and self._operation_lock.acquire(timeout=35):
            try:
                self._execution_owner.close()
                self._execution_owner = None
            finally:
                self._operation_lock.release()
