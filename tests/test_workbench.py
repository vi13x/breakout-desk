"""Research orchestration never writes trade ledgers or calls an execution transport."""

import copy
import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from walt_breakout.workbench import Workbench

AT = 1_800_000_000_000


class Controller:
    def __init__(self, cfg, directory):
        self.cfg, self.data_dir = cfg, directory
        self.data_dir.mkdir(exist_ok=True)

    def _config(self, profile):
        return replace(self.cfg, state_path=self.data_dir / f"{profile}.sqlite3")

    def get_snapshot(self):
        return {
            "profile": "pro",
            "running": False,
            "account": {"cash": "5", "equity": "5", "positions": {}},
        }


class Market:
    def __init__(self):
        self.calls = []
        self.before_history = lambda: None
        self.rows = [
            {
                "time": (AT // 60_000 - 120 + i) * 60,
                "open": 100,
                "high": 101,
                "low": 99,
                "close": 100 + i / 100,
                "volume": 10,
            }
            for i in range(121)
        ]

    def snapshot(self):
        return {
            "connection_status": "live",
            "stale": False,
            "catalog": [{"symbol": symbol, "available": True} for symbol in ("BTC", "ETH", "SOL")],
            "tickers": {
                symbol: {"price": 100, "change24h": 0, "updated_ms": AT}
                for symbol in ("BTC", "ETH", "SOL")
            },
        }

    def history(self, symbol, interval, limit, *, select=True):
        self.calls.append((symbol, interval, limit, select))
        self.before_history()
        return copy.deepcopy(self.rows[-limit:])


class Live:
    def __init__(self):
        self._lock = threading.RLock()
        self._contracts = {}
        self.calls = []

    def snapshot(self):
        return {
            "history": [
                {
                    "id": "live-close",
                    "state": "confirmed",
                    "kind": "close",
                    "created_ms": AT,
                    "symbol": "BTC",
                    "amount": "100",
                    "order_id": "order-1",
                }
            ]
        }

    def call(self, *args):
        self.calls.append(args)
        raise AssertionError("Research must never contact execution transport")


class Lab:
    def __init__(self, cfg, directory):
        self.calls, self.shutdown_called = [], False
        self.state = {"id": None, "status": "idle", "progress": 0, "result": None, "spec": None}

    def submit(self, spec, rows):
        self.calls.append((copy.deepcopy(spec), copy.deepcopy(rows)))
        self.state.update(id="job-1", status="queued", spec=copy.deepcopy(spec))
        return copy.deepcopy(self.state)

    def snapshot(self, ident=None):
        if ident not in (None, "job-1"):
            raise ValueError("Unknown study")
        return copy.deepcopy(self.state)

    def status(self):
        return {
            key: value for key, value in self.snapshot().items() if key not in {"result", "spec"}
        }

    def cancel(self, ident):
        self.state["status"] = "cancelled"
        return self.snapshot(ident)

    def shutdown(self):
        self.shutdown_called = True


@pytest.fixture
def bench(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr("walt_breakout.workbench.ResearchLab", Lab)
    monkeypatch.setattr("walt_breakout.workbench.now_ms", lambda: AT)
    controller, market, live = Controller(cfg, tmp_path / "desktop"), Market(), Live()
    emitted = []
    workbench = Workbench(controller, market, live, emit=emitted.append)
    workbench.emitted = emitted
    try:
        yield workbench
    finally:
        workbench.shutdown()


def ledger(bench):
    path = bench.controller.data_dir / "pro.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE events(id INTEGER PRIMARY KEY,timestamp_ms INTEGER,payload TEXT)"
        )
        rows = []
        for number, (opening, closing, pnl) in enumerate(((100, 101, ".97"), (101, 100, "-1.03"))):
            stamp = AT - 240_000 + number * 120_000
            rows.extend(
                [
                    (
                        stamp,
                        json.dumps(
                            {
                                "type": "paper_open",
                                "symbol": "SOL",
                                "side": "long",
                                "entry": str(opening),
                                "quantity": "1",
                                "opened_ms": stamp,
                                "entry_fee": ".01",
                            }
                        ),
                    ),
                    (
                        stamp + 60_000,
                        json.dumps(
                            {
                                "type": "paper_close",
                                "symbol": "SOL",
                                "side": "long",
                                "entry": str(opening),
                                "exit": str(closing),
                                "quantity": "1",
                                "opened_ms": stamp,
                                "closed_ms": stamp + 60_000,
                                "entry_fee": ".01",
                                "exit_fee": ".01",
                                "funding": ".01",
                                "net_pnl": pnl,
                                "gross_pnl": str(closing - opening),
                                "reason": "take_profit" if number == 0 else "stop_loss",
                                "strategy": "breakout",
                            }
                        ),
                    ),
                ]
            )
        rows.append((AT, "{malformed"))
        connection.executemany("INSERT INTO events(timestamp_ms,payload) VALUES(?,?)", rows)
    return path


def test_snapshot_is_local_lightweight_and_has_no_execution_side_effects(bench):
    snapshot = bench.snapshot()
    assert snapshot["alerts_enabled"] == 0 and snapshot["workspaces"]["revision"] == 0
    assert snapshot["lab"]["status"] == "idle" and "result" not in snapshot["lab"]
    assert not bench.market.calls and not bench.live.calls
    assert not any(
        (bench.controller.data_dir / f"{name}.sqlite3").exists()
        for name in ("pro", "guarded", "catalog", "isolated")
    )


def test_analytics_reads_closed_paper_ledger_only_without_changing_it(bench):
    path = ledger(bench)
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    result = bench.analytics({"profile": "pro"})
    assert result["summary"]["trades"] == 2 and result["summary"]["net_pnl"] == "-0.06"
    assert result["summary"]["closing_equity"] == "4.94"
    assert len(result["trades"]) == 2 and all(row["source"] == "paper" for row in result["trades"])
    assert not result["unrealized_pnl_included"]
    assert result["execution"]["realized_pnl"] is None
    assert result["execution"]["unmeasurable_realized_pnl"] == 1
    assert hashlib.sha256(path.read_bytes()).hexdigest() == checksum
    assert not bench.live.calls and not bench.market.calls


def test_notes_cas_are_joined_by_trade_id_and_do_not_touch_trade_ledger(bench):
    path = ledger(bench)
    before = path.read_bytes()
    trade = bench.analytics()["trades"][0]
    saved = bench.journal_save(
        trade["id"], {"notes": "Проверить вход", "tags": ["разбор"], "favorite": True}, 0
    )
    assert saved["revision"] == 1
    with pytest.raises(ValueError):
        bench.journal_save(trade["id"], {"notes": "Stale"}, 0)
    result = bench.analytics()
    noted = next(row for row in result["trades"] if row["id"] == trade["id"])
    assert noted["review"]["notes"] == "Проверить вход"
    assert path.read_bytes() == before


def test_analytics_joins_selected_trade_notes_past_first_journal_page(bench):
    ledger(bench)
    trade = bench.analytics()["trades"][0]
    note = bench.journal_save(trade["id"], {"notes": "Older selected trade"}, 0)
    list_entries = bench.journal.list_entries
    requested = []

    def only_selected(filters=None, limit=100, offset=0):
        # Model 500 more recent notes hiding this selected trade on the global
        # first page, without making the regression test write 501 annotations.
        if filters is None:
            return {"items": [], "total": 501, "limit": limit, "offset": offset}
        requested.extend(filters["trade_ids"])
        return list_entries(filters, limit, offset)

    bench.journal.list_entries = only_selected
    selected = next(row for row in bench.analytics()["trades"] if row["id"] == trade["id"])
    assert requested and trade["id"] in requested
    assert selected["review"]["notes"] == note["notes"]


def test_export_files_are_dedicated_and_traversal_cannot_open_account_files(bench):
    ledger(bench)
    exported = bench.export_trades({"profile": "pro", "side": "long"})
    path = bench.export_path(exported["file_id"])
    assert path.is_relative_to((bench.directory / "exports").resolve())
    assert path.suffix == ".csv" and "SOL" in path.read_text(encoding="utf-8-sig")
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
    assert b"\r\r\n" not in path.read_bytes()
    assert path.read_text(encoding="utf-8-sig").split(",")[0] == "id"
    for identifier in (
        "../pro.sqlite3",
        "/etc/passwd",
        "..\\settings.json",
        "%2e%2e%2fsecret.csv",
        "missing.csv",
    ):
        with pytest.raises(ValueError):
            bench.export_path(identifier)
    with pytest.raises(ValueError):
        bench._export("text", "csv", "../outside")


def test_empty_or_missing_ledger_has_no_invented_trades_and_invalid_profile_is_rejected(bench):
    result = bench.analytics()
    assert result["summary"]["trades"] == 0 and result["ledger"]["events"] == 0
    for profile in ("../guarded", "live", "unknown", {}, []):
        with pytest.raises(ValueError):
            bench.analytics({"profile": profile})


def test_large_ledger_read_is_bounded_and_explicitly_marked_as_limited(bench):
    path = bench.controller.data_dir / "pro.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE events(id INTEGER PRIMARY KEY,timestamp_ms INTEGER,payload TEXT)"
        )
        connection.executemany(
            "INSERT INTO events(timestamp_ms,payload) VALUES(?,?)",
            [(AT, '{"type":"heartbeat"}')] * 10010,
        )
    events, metadata = bench._paper_events("pro")
    assert len(events) == 10_000 and metadata["limited"] is True
    assert events[0]["id"] == 11 and events[-1]["id"] == 10010


def test_demo_and_csv_studies_do_not_contact_market_or_live_account(bench):
    result = bench.submit_lab({"source": "demo", "symbol": "BTC", "mode": "breakout", "bars": 100})
    assert result["id"] == "job-1" and len(bench.lab.calls[0][1]) == 100
    assert not bench.market.calls and not bench.live.calls
    bench.lab.cancel("job-1")
    csv = "symbol,start_ms,open,high,low,close,volume\nBTC,1767225600000,100,101,99,100,10\n"
    bench.submit_lab({"source": "csv", "symbol": "BTC", "bars": 100}, csv)
    assert len(bench.lab.calls[-1][1]) == 1 and not bench.market.calls


def test_public_study_uses_closed_minutes_without_changing_selected_chart_market(bench):
    bench.submit_lab({"source": "public", "symbol": "BTC", "mode": "breakout", "bars": 100})
    assert bench.market.calls == [("BTC", "1m", 100, False)]
    rows = bench.lab.calls[0][1]
    assert len(rows) == 99 and all(row["time"] * 1000 + 60_000 <= AT for row in rows)
    assert not bench.live.calls


def test_input_limits_and_running_job_reject_before_new_network_fetch(bench):
    for values in (
        {"bars": True},
        {"bars": 99},
        {"bars": 20001},
        {"symbol": "UNKNOWN"},
        {"source": "public", "bars": 1001},
    ):
        with pytest.raises(ValueError):
            bench.submit_lab({"source": "public", "symbol": "BTC", **values})
    assert not bench.market.calls
    bench.lab.state["status"] = "running"
    with pytest.raises(ValueError, match="текущее"):
        bench.submit_lab({"source": "public", "symbol": "BTC", "bars": 100})
    assert not bench.market.calls
    bench.lab.state["status"] = "idle"
    with pytest.raises(ValueError):
        bench.submit_lab({"source": "csv", "symbol": "BTC", "bars": 100}, "x" * 3_000_001)


def test_overlapping_fetch_is_rejected_without_spawning_another_request(bench):
    entered, release = threading.Event(), threading.Event()
    errors = []

    def pause():
        entered.set()
        assert release.wait(2)

    bench.market.before_history = pause

    def submit():
        try:
            bench.submit_lab({"source": "public", "symbol": "BTC", "bars": 100})
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=submit)
    thread.start()
    try:
        assert entered.wait(1)
        with pytest.raises(ValueError, match="загружается"):
            bench.submit_lab({"source": "public", "symbol": "ETH", "bars": 100})
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and not errors and len(bench.market.calls) == 1


def test_completed_lab_export_is_json_and_status_remains_bounded(bench):
    with pytest.raises(ValueError):
        bench.lab_export()
    bench.lab.state.update(
        id="job-1",
        status="completed",
        result={"mode": "paper_research", "trades": []},
        spec={"source": "demo"},
    )
    exported = bench.lab_export("job-1")
    assert (
        json.loads(bench.export_path(exported["file_id"]).read_text()) == bench.lab.state["result"]
    )
    assert "result" not in bench.snapshot()["lab"] and "spec" not in bench.snapshot()["lab"]


def test_alert_monitor_only_evaluates_local_snapshots_and_preserves_telegram_opt_in(bench):
    bench.alerts.create({"symbol": "BTC", "kind": "above", "threshold": "99"})
    bench.alerts.create(
        {"symbol": "ETH", "kind": "above", "threshold": "99", "notify_telegram": True}
    )
    assert bench.start() and not bench.start()
    deadline = time.monotonic() + 2
    while len(bench.emitted) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    bench.shutdown()
    assert len(bench.emitted) == 2
    assert {row["notify_telegram"] for row in bench.emitted} == {True, False}
    assert not bench.market.calls and not bench.live.calls
    assert bench.snapshot()["alerts_enabled"] == 0


def test_correlations_use_closed_data_without_market_selection_and_validate_limits(bench):
    bench.market.rows = [
        {"time": (AT // 60_000 - 60 + i) * 60, "close": 100 + (i % 5)} for i in range(61)
    ]
    result = bench.correlations(["BTC", "ETH"], bars=50)
    assert result["symbols"] == ["BTC", "ETH"]
    assert bench.market.calls == [("BTC", "1m", 50, False), ("ETH", "1m", 50, False)]
    assert all(row["samples"] == 48 for row in result["cells"])
    for symbols, bars in (
        (["BTC", "BTC"], 100),
        (["BTC"], 100),
        (["BTC", "UNKNOWN"], 100),
        ([{}, "BTC"], 100),
        ([[], "BTC"], 100),
        (["BTC", "ETH"], 49),
    ):
        with pytest.raises(ValueError):
            bench.correlations(symbols, bars)


def test_optional_alert_store_failure_does_not_disable_workspace_or_paper_analytics(
    cfg, tmp_path, monkeypatch
):
    monkeypatch.setattr("walt_breakout.workbench.ResearchLab", Lab)

    def unavailable(*args, **kwargs):
        raise OSError("private system error")

    monkeypatch.setattr("walt_breakout.workbench.PriceAlertStore", unavailable)
    bench = Workbench(Controller(cfg, tmp_path / "isolated"), Market(), Live())
    try:
        snapshot = bench.snapshot()
        assert "alerts" in snapshot["errors"] and "private system error" not in json.dumps(snapshot)
        assert snapshot["workspaces"]["active_id"] == "default"
        assert bench.analytics()["summary"]["trades"] == 0
    finally:
        bench.shutdown()


def test_optional_notes_failure_preserves_unannotated_paper_statistics(bench):
    ledger(bench)
    bench.journal = None
    bench._errors["journal"] = "Личные заметки недоступны"
    result = bench.analytics()
    assert result["summary"]["trades"] == 2
    assert result["summary"]["net_pnl"] == "-0.06"
    assert all(row.get("review") is None for row in result["trades"])
    assert "journal" in bench.snapshot()["errors"]
    assert not bench.live.calls and not bench.market.calls


def test_optional_lab_runtime_failure_does_not_break_core_workbench_snapshot(bench, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("private file-system detail")

    monkeypatch.setattr(bench.lab, "status", unavailable)
    result = bench.snapshot()
    assert "lab" in result["errors"]
    assert "private file-system detail" not in json.dumps(result)
    assert result["workspaces"]["active_id"] == "default"
    assert result["alerts_enabled"] == 0


def test_risk_planning_and_seeded_stress_are_local_and_never_apply_live_limits(bench):
    original = bench.controller.cfg
    planned = bench.risk_scenario({"capital": "5", "positions": 2})
    assert planned["mode"] == "risk_scenario" and planned["positions"] == 2
    assert bench.controller.cfg == original
    with pytest.raises(ValueError, match="закрытые"):
        bench.stress({"runs": 100, "seed": 23})
    path = ledger(bench)
    before = path.read_bytes()
    first = bench.stress({"runs": 100, "seed": 23, "horizon": 2})
    again = bench.stress({"runs": 100, "seed": 23, "horizon": 2})
    assert first == again and first["observations"] == 2
    assert first["kind"] == "fixed_pnl_bootstrap" and len(first["sample_paths"]) <= 8
    assert path.read_bytes() == before and bench.controller.cfg == original
    assert not bench.live.calls and not bench.market.calls


def test_portfolio_uses_requested_account_mode_and_copies_confirmed_contract_metadata(bench):
    bench.live._contracts = {"BTC": {"taker_fee_pct": "0", "price_slippage": "0"}}
    exchange = {
        "positions": {
            "paper": [],
            "walt": [
                {
                    "symbol": "BTC",
                    "side": "long",
                    "quantity": ".01",
                    "entry": "100",
                    "margin": "1",
                    "stop": "99",
                }
            ],
        }
    }
    bot = {"account": {"cash": "500", "equity": "500"}}
    live = {"account": {"available": "1"}, "risk_policy": {"capital_limit": "5"}}
    prior = copy.deepcopy((exchange, bot, live, bench.live._contracts))
    result = bench.portfolio("walt", exchange, bot, live, bench.market.snapshot())
    assert result["positions"] == 1 and result["allocated_capital"] == "2"
    assert result["rows"][0]["cost_basis"] == "venue_metadata"
    assert (exchange, bot, live, bench.live._contracts) == prior
    assert not bench.live.calls and not bench.market.calls
