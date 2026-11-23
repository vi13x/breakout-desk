"""Forward-only comparison using real strategy/risk rules and inert public data."""

import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from conftest import AT

from walt_breakout import paper_league as league_module
from walt_breakout.models import dec
from walt_breakout.paper_league import LeagueService


class PublicMarket:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.rows = []
        last = dec(100)
        for index in range(180):
            closing = last + dec(".01")
            self.rows.append(self.bar(index, last, closing))
            last = closing
        self.price = str(last)
        self.catalog = [{"symbol": "SOL", "available": True}, {"symbol": "ETH", "available": True}]
        self.status = "live"
        self.stale = False
        self.age = 0
        self.fail_history = False

    @staticmethod
    def bar(index, opening, closing, volume=10):
        return {
            "time": (AT + index * 60_000) // 1000,
            "open": str(opening),
            "high": str(max(opening, closing) + dec(".4")),
            "low": str(min(opening, closing) - dec(".4")),
            "close": str(closing),
            "volume": str(volume),
        }

    def snapshot(self):
        return {
            "connection_status": self.status,
            "stale": self.stale,
            "catalog": copy.deepcopy(self.catalog),
            "tickers": {
                symbol: {
                    "price": self.price,
                    "updated_ms": self.clock[0] - self.age,
                    "bid": "1",
                    "ask": "10000",
                }
                for symbol in ("SOL", "ETH")
            },
        }

    def history(self, symbol, interval, limit, *, select=True):
        self.calls.append((symbol, interval, limit, select))
        if self.fail_history:
            raise RuntimeError("synthetic offline history")
        return copy.deepcopy(self.rows[-limit:])

    def add(self, movement="1.6", volume=40):
        index = len(self.rows)
        opening = dec(self.rows[-1]["close"])
        closing = opening + dec(movement)
        self.rows.append(self.bar(index, opening, closing, volume))
        self.price = str(closing)
        self.clock[0] = AT + (index + 1) * 60_000 + 3000


@pytest.fixture
def league(tmp_path, cfg):
    clock = [AT + 180 * 60_000 + 3000]
    market = PublicMarket(clock)
    service = LeagueService(
        lambda: cfg, market, tmp_path / "league", clock_ms=lambda: clock[0], autostart_worker=False
    )
    yield service, market, clock
    service.shutdown()


def spec(**changes):
    return {
        "symbols": ["SOL"],
        "modes": ["breakout", "adaptive"],
        "initial_balance": "5",
        "interval": "1m",
        **changes,
    }


def open_positions(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.add()
    service.tick()
    market.add()
    service.tick()
    assert all(row["open_positions"] == 1 for row in service.snapshot()["rows"])
    return service, market, clock


def test_construction_is_idle_and_does_not_read_config_or_market(tmp_path):
    def forbidden():
        raise AssertionError("idle construction must not query config or public source")

    service = LeagueService(forbidden, None, tmp_path / "league", autostart_worker=False)
    assert service.snapshot()["status"] == "stopped"
    assert service.snapshot()["run_id"] is None
    assert service.detail()["strategies"] == []
    assert not list((tmp_path / "league").glob("*.json"))
    service.shutdown()


def test_warmup_uses_one_fetch_for_all_strategies_and_never_opens_from_past(league):
    service, market, clock = league
    market.rows[-2]["volume"] = "1000"
    market.rows[-1]["volume"] = "1000"
    assert service.start(spec())["status"] == "starting"
    assert not market.calls
    service.tick()
    state = service.snapshot()
    assert state["status"] == "running"
    assert all(row["trades"] == row["open_positions"] == 0 for row in state["rows"])
    assert len(market.calls) == 1 and market.calls[0][-1] is False
    assert all(not row["events"] for row in service.detail()["strategies"])
    assert state["cost_model"]["quote"].startswith("Modeled")
    assert state["cost_model"]["fee_rate"] == str(service._engines["breakout"].config.risk.fee_rate)


def test_real_closed_bar_rules_open_independent_accounts_with_equal_risk(league):
    service, market, clock = open_positions(league)
    first, second = service._engines.values()
    assert first.account is not second.account
    assert first.store is not second.store
    assert first.account.positions["SOL"] is not second.account.positions["SOL"]
    assert first.account.cash == second.account.cash < 5
    assert first.account.positions["SOL"].quantity == second.account.positions["SOL"].quantity
    assert first.config.risk == second.config.risk
    assert len(market.calls) == 3
    assert all(row["trades"] == 0 for row in service.snapshot()["rows"])
    assert service.snapshot()["rows"][0]["fees"] != "0"


def test_quote_targets_close_with_real_paper_cost_accounting(league):
    service, market, clock = open_positions(league)
    target = service._engines["breakout"].account.positions["SOL"].target
    market.price = str(target * dec("1.01"))
    clock[0] += 1000
    service.tick()
    for row in service.detail()["strategies"]:
        assert row["stats"]["trades"] == 1 and row["stats"]["wins"] == 1
        assert row["stats"]["open_positions"] == 0
        trade = row["trades"][0]
        assert trade["reason"] == "take_profit"
        assert dec(trade["net_pnl"]) == (
            dec(trade["gross_pnl"])
            - dec(trade["entry_fee"])
            - dec(trade["exit_fee"])
            - dec(trade["funding"])
        )
        assert dec(row["stats"]["fees"]) == dec(trade["entry_fee"]) + dec(trade["exit_fee"])
        assert dec(row["stats"]["cash"]) == dec(5) + dec(trade["net_pnl"])
        assert trade["signal_key"] and trade["stop"] and trade["target"]


def test_duplicate_ticks_and_cached_history_do_not_repeat_decisions(league):
    service, market, clock = open_positions(league)
    events = [len(row["events"]) for row in service.detail()["strategies"]]
    calls = len(market.calls)
    service.tick()
    clock[0] += 1000
    service.tick()
    assert [len(row["events"]) for row in service.detail()["strategies"]] == events
    assert len(market.calls) == calls
    assert all(engine.account.day_entries == 1 for engine in service._engines.values())


def test_stop_preserves_positions_and_next_start_creates_a_separate_archived_run(league):
    service, market, clock = open_positions(league)
    original = service.snapshot()["run_id"]
    stopped = service.stop()
    assert stopped["status"] == "stopped"
    assert all(row["open_positions"] == 1 for row in stopped["rows"])
    old = service.detail(original)
    assert all(not row["trades"] for row in old["strategies"])
    new = service.start(spec())
    assert new["run_id"] != original
    assert all(row["cash"] == "5" and row["open_positions"] == 0 for row in new["rows"])
    assert service.detail(original)["strategies"][0]["positions"]
    assert len(service.snapshot()["runs"]) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"modes": []},
        {"modes": ["breakout"] * 2},
        {"modes": ["unavailable"]},
        {"symbols": []},
        {"symbols": ["SOL", "SOL"]},
        {"symbols": ["FAKE"]},
        {"symbols": [{"symbol": "SOL"}]},
        {"modes": [{}]},
        {"initial_balance": "NaN"},
        {"initial_balance": True},
        {"initial_balance": ".1"},
        {"interval": "15m"},
        {"spread_bps": -1},
        {"spread_bps": "Infinity"},
        {"fee_rate": "0"},
    ],
)
def test_invalid_configuration_does_not_create_an_account(league, changes):
    service, market, clock = league
    with pytest.raises(ValueError):
        service.start(spec(**changes))
    assert service.snapshot()["run_id"] is None
    assert not list(service.directory.glob("*.json"))


def test_unsupported_catalog_instrument_is_not_substituted(league):
    service, market, clock = league
    market.catalog[0]["available"] = False
    with pytest.raises(ValueError, match="подтверждённым"):
        service.start(spec())
    assert not market.calls


@pytest.mark.parametrize("condition", ["stale", "disconnected", "old_price", "future_price"])
def test_unfresh_sources_never_open_a_position(league, condition):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.add()
    service.tick()
    market.add()
    if condition == "stale":
        market.stale = True
    elif condition == "disconnected":
        market.status = "reconnecting"
    elif condition == "old_price":
        market.age = 20_000
    else:
        market.age = -1000
    service.tick()
    assert all(row["open_positions"] == row["trades"] == 0 for row in service.snapshot()["rows"])
    assert service.snapshot()["data_status"] == "waiting_quotes"


def test_quote_must_follow_the_signal_close_even_when_its_age_is_small(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.add()
    service.tick()
    market.add()
    market.age = 4000
    service.tick()
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])
    assert all(
        row["skip_reasons"].get("fresh_quote_after_signal_required") == 1
        for row in service.detail()["strategies"]
    )


def test_late_catchup_updates_history_without_opening_hindsight_trades(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.add()
    market.add()
    clock[0] += 30_000
    service.tick()
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])
    assert all(not row["events"] for row in service.detail()["strategies"])
    assert all(
        engine.strategy.history[("SOL", "1m")][-1].end_ms == AT + 182 * 60_000
        for engine in service._engines.values()
    )


def test_slow_history_cannot_open_a_signal_with_the_prefetch_clock_or_quote(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.add()
    service.tick()
    market.add()
    history = market.history

    def delayed(*args, **kwargs):
        result = history(*args, **kwargs)
        clock[0] += 20_000
        return result

    market.history = delayed
    service.tick()
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])
    assert service.snapshot()["updated_ms"] == clock[0]
    assert all(not row["events"] for row in service.detail()["strategies"])


def test_prices_are_refreshed_after_http_before_any_entry_is_sized(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.add()
    service.tick()
    market.add()
    history = market.history

    def delayed(*args, **kwargs):
        result = history(*args, **kwargs)
        clock[0] += 1000
        market.price = str(dec(market.price) * dec("1.1"))
        return result

    market.history = delayed
    service.tick()
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])
    assert all(
        row["skip_reasons"].get("price_moved") == 1 for row in service.detail()["strategies"]
    )


def test_missing_history_does_not_award_a_quote_target_before_recovering_an_earlier_stop(league):
    service, market, clock = open_positions(league)
    position = service._engines["breakout"].account.positions["SOL"]
    market.add(".01", 10)  # Unknown path in the entry minute is deliberately not replayed.
    market.add(".01", 10)
    market.rows[-1]["low"] = str(position.stop - 1)
    market.rows[-1]["high"] = str(position.target + 1)
    market.price = str(position.target + 1)
    market.fail_history = True
    service.tick()
    assert service.snapshot()["data_status"] == "waiting_history"
    assert all(
        row["open_positions"] == 1 and row["trades"] == 0 for row in service.snapshot()["rows"]
    )
    market.fail_history = False
    clock[0] += 5000
    service.tick()
    assert service.snapshot()["data_status"] == "fresh"
    assert all(
        row["trades"][0]["reason"] == "bar_stop_loss" for row in service.detail()["strategies"]
    )
    assert all(dec(row["stats"]["net_pnl"]) < 0 for row in service.detail()["strategies"])


@pytest.mark.parametrize("side", ["long", "short"])
def test_five_minute_mode_evaluates_only_closed_five_minute_signals(league, side):
    service, market, clock = league
    sign = dec(1 if side == "long" else -1)
    market.rows = []
    previous = dec(100)
    for index in range(200):
        closing = previous + sign * dec(".002")
        market.rows.append(market.bar(index, previous, closing, 2))
        previous = closing
    market.price = str(previous)
    clock[0] = AT + 200 * 60_000 + 3000
    service.start(spec(interval="5m"))
    service.tick()
    for _ in range(10):
        market.add(str(sign * dec(".32")), 8)
        service.tick()
        if len(market.rows) < 210:
            assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])
    assert all(row["open_positions"] == 1 for row in service.snapshot()["rows"])
    assert all(engine.account.positions["SOL"].side == side for engine in service._engines.values())
    assert all(
        event["signal"]["interval"] == "5m"
        for row in service.detail()["strategies"]
        for event in row["events"]
        if event["type"] == "signal"
    )


def test_reversible_history_failure_retries_without_losing_the_account(league):
    service, market, clock = league
    service.start(spec())
    market.fail_history = True
    service.tick()
    assert service.snapshot()["status"] == "warming"
    assert service.snapshot()["data_status"] == "waiting_history"
    market.fail_history = False
    clock[0] += 5000
    service.tick()
    assert service.snapshot()["status"] == "running"
    assert service.snapshot()["data_status"] == "fresh"
    assert all(not engine.account.halted for engine in service._engines.values())


def test_irrecoverable_missing_candles_halt_new_entries_without_filling_the_gap(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    market.rows = [market.bar(index, dec(100), dec("100.01")) for index in range(500, 680)]
    clock[0] = AT + 680 * 60_000 + 3000
    market.price = "100.01"
    service.tick()
    assert all(
        engine.account.halted == "unrecoverable_data_gap" for engine in service._engines.values()
    )
    assert any("пропуск" in issue for issue in service.snapshot()["issues"])
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])


def test_live_bar_extremes_cannot_trigger_a_future_entry_or_exit(league):
    service, market, clock = open_positions(league)
    future = market.bar(182, dec(market.price), dec(market.price) + 5, volume=1000)
    future["low"] = "1"
    future["high"] = "1000"
    market.rows.append(future)
    clock[0] += 1000
    service.tick()
    assert all(
        row["open_positions"] == 1 and row["trades"] == 0 for row in service.snapshot()["rows"]
    )


def test_venue_minimum_and_frozen_risk_are_not_relaxed_for_small_capital(league, cfg):
    service, market, clock = league
    service.config_factory = lambda: replace(
        cfg, markets={**cfg.markets, "SOL": replace(cfg.markets["SOL"], min_margin=dec(100))}
    )
    service.start(spec())
    service.tick()
    market.add()
    service.tick()
    market.add()
    service.tick()
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])
    assert all(
        row["skip_reasons"]["below_minimum_under_risk_limit"] == 1
        for row in service.detail()["strategies"]
    )
    service.stop()
    service.start(spec(initial_balance="100"))
    assert all(
        engine.config.risk.capital_limit == cfg.risk.capital_limit
        for engine in service._engines.values()
    )


def test_parameters_are_captured_once_per_mode_without_changing_live_config(league, cfg):
    service, market, clock = league
    seen = []

    def parameters(config):
        seen.append(config.strategy.mode)
        return replace(config, strategy=replace(config.strategy, lookback=25))

    service.strategy_parameters = parameters
    service.start(spec())
    assert seen == ["breakout", "adaptive"]
    assert cfg.strategy.lookback == 20
    service.tick()
    assert all(
        row["config"]["strategy"]["lookback"] == 25 for row in service.detail()["strategies"]
    )
    assert seen == ["breakout", "adaptive"]
    assert all(not engine.config.telegram_enabled for engine in service._engines.values())
    assert not any(path.is_file() for path in service.directory.rglob("*.sqlite3"))


def test_long_periods_really_warm_up_when_the_source_profile_has_a_short_ring(league, cfg):
    service, market, clock = league
    source = replace(
        cfg,
        strategy=replace(cfg.strategy, lookback=100, atr_period=100, ema_fast=50, ema_slow=100),
        feed=replace(cfg.feed, history_bars=60, recovery_max_bars=60),
    )
    service.config_factory = lambda: source
    market.rows = []
    previous = dec(100)
    for index in range(600):
        closing = previous + dec(".01")
        market.rows.append(market.bar(index, previous, closing))
        previous = closing
    market.price = str(previous)
    clock[0] = AT + 600 * 60_000 + 3000
    service.start(spec())
    service.tick()
    for engine in service._engines.values():
        assert len(engine.strategy.history[("SOL", "1m")]) >= 103
        assert len(engine.strategy.history[("SOL", "5m")]) >= 103
        assert engine.strategy.history[("SOL", "5m")][-1].end_ms == clock[0] - 3000
        assert engine.analysis.metrics("SOL", "5m", clock[0] - 3000)["atr_pct"] > 0
        assert engine.config.feed.recovery_max_bars >= len(engine.strategy.history[("SOL", "5m")])
        assert engine.config.risk == cfg.risk
    assert source.feed.history_bars == 60
    assert all(row["open_positions"] == 0 for row in service.snapshot()["rows"])


def test_bad_parameter_adapter_cannot_increase_risk_or_leave_a_starting_run(league):
    service, market, clock = league
    service.strategy_parameters = lambda cfg: replace(
        cfg, risk=replace(cfg.risk, per_trade_pct=dec(".9"))
    )
    with pytest.raises(ValueError, match="риск"):
        service.start(spec())
    assert service.snapshot()["run_id"] is None
    service.strategy_parameters = None
    assert service.start(spec())["status"] == "starting"


def test_second_mode_failure_restores_previous_stopped_run_and_runtime(league):
    service, market, clock = open_positions(league)
    original = service.stop()["run_id"]
    prior = service.detail()

    def parameters(config):
        if config.strategy.mode == "adaptive":
            raise ValueError("synthetic second mode failure")
        return config

    service.strategy_parameters = parameters
    with pytest.raises(ValueError, match="second mode"):
        service.start(spec())
    assert service.snapshot()["run_id"] == original
    assert service.snapshot()["status"] == "stopped"
    assert service.detail()["strategies"] == prior["strategies"]
    service.strategy_parameters = None
    assert service.start(spec())["run_id"] != original


def test_persist_failure_does_not_leave_an_active_run_or_locked_service(league, monkeypatch):
    service, market, clock = league
    persist = service._persist

    def fail():
        raise OSError("synthetic full disk")

    monkeypatch.setattr(service, "_persist", fail)
    with pytest.raises(OSError, match="full disk"):
        service.start(spec())
    assert service.snapshot()["status"] == "stopped"
    assert service.snapshot()["run_id"] is None
    monkeypatch.setattr(service, "_persist", persist)
    assert service.start(spec())["status"] == "starting"


@pytest.mark.parametrize("has_previous", [False, True])
def test_index_write_failure_rolls_back_only_the_new_unpublished_report(
    league, monkeypatch, has_previous
):
    service, market, clock = league
    previous = None
    if has_previous:
        service.start(spec())
        previous = service.stop()["run_id"]
    files_before = {path.name: path.read_bytes() for path in service.directory.glob("*.json")}
    write = league_module._write_json

    def fail_index(path, value):
        if path.name == "index.json":
            raise OSError("synthetic index write failure after report commit")
        return write(path, value)

    monkeypatch.setattr(league_module, "_write_json", fail_index)
    with pytest.raises(OSError, match="after report commit"):
        service.start(spec())
    assert {
        path.name: path.read_bytes() for path in service.directory.glob("*.json")
    } == files_before
    assert service.snapshot()["status"] == "stopped"
    assert service.snapshot()["run_id"] == previous
    monkeypatch.setattr(league_module, "_write_json", write)
    restored = LeagueService(
        service.config_factory,
        market,
        service.directory,
        clock_ms=lambda: clock[0],
        autostart_worker=False,
    )
    try:
        assert restored.snapshot()["status"] == "stopped"
        assert restored.start(spec())["status"] == "starting"
        if previous:
            assert restored.detail(previous)["run"]["id"] == previous
    finally:
        restored.shutdown()


def test_clock_rollback_skips_processing_and_never_moves_report_time_back(league):
    service, market, clock = league
    service.start(spec())
    service.tick()
    previous = service.snapshot()["updated_ms"]
    clock[0] -= 60_000
    service.tick()
    assert service.snapshot()["updated_ms"] == previous
    assert any("Часы" in issue for issue in service.snapshot()["issues"])
    assert service.stop()["updated_ms"] == previous


def test_open_positions_survive_report_reload_but_never_auto_resume(league):
    service, market, clock = open_positions(league)
    ident = service.snapshot()["run_id"]
    service.stop()
    report_path = service.directory / f"{ident}.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["run"]["status"] = "running"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    restored = LeagueService(
        lambda: None, market, service.directory, clock_ms=lambda: clock[0], autostart_worker=False
    )
    assert restored.snapshot()["status"] == "interrupted"
    assert restored._thread is None
    assert all(row["open_positions"] == 1 for row in restored.snapshot()["rows"])
    assert all(not row["trades"] for row in restored.detail()["strategies"])
    restored.shutdown()


@pytest.mark.parametrize("file", ["index.json", "report"])
def test_corrupt_archive_is_reported_without_resetting_or_overwriting(league, file):
    service, market, clock = league
    service.start(spec())
    service.stop()
    path = service.directory / (
        f"{service.snapshot()['run_id']}.json" if file == "report" else file
    )
    path.write_text("{broken", encoding="utf-8")
    restored = LeagueService(lambda: None, market, service.directory, autostart_worker=False)
    assert restored.snapshot()["status"] == "failed"
    with pytest.raises(ValueError, match="повреждено"):
        restored.start(spec())
    assert path.read_text(encoding="utf-8") == "{broken"
    restored.shutdown()


@pytest.mark.parametrize("broken", ["null_run", "null_issues", "null_event"])
def test_structurally_corrupt_json_stays_optional_and_never_raises_attribute_error(league, broken):
    service, market, clock = league
    service.start(spec())
    service.stop()
    path = service.directory / f"{service.snapshot()['run_id']}.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    if broken == "null_run":
        report["run"] = None
    elif broken == "null_issues":
        report["issues"] = None
    else:
        report["strategies"][0]["events"] = [None]
    path.write_text(json.dumps(report), encoding="utf-8")
    raw = path.read_bytes()
    restored = LeagueService(lambda: None, market, service.directory, autostart_worker=False)
    assert restored.snapshot()["status"] == "failed"
    with pytest.raises(ValueError, match="повреждено"):
        restored.start(spec())
    assert path.read_bytes() == raw
    restored.shutdown()


def test_snapshot_and_detail_are_copies_and_historical_paths_are_allowlisted(league):
    service, market, clock = league
    service.start(spec())
    snapshot = service.snapshot()
    snapshot["rows"][0]["cash"] = "999"
    detail = service.detail()
    detail["strategies"][0]["config"]["risk"]["per_trade_pct"] = "1"
    assert service.snapshot()["rows"][0]["cash"] == "5"
    assert service.detail()["strategies"][0]["config"]["risk"]["per_trade_pct"] != "1"
    with pytest.raises(ValueError):
        service.detail("../index")


def test_two_concurrent_starts_allow_one_account_set(league):
    service, market, clock = league

    def start():
        try:
            return service.start(spec())["run_id"]
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: start(), range(2)))
    assert sum(outcome is not None for outcome in outcomes) == 1
    assert len(service.snapshot()["runs"]) == 1


def test_second_process_owner_is_rejected_without_touching_the_first(league):
    service, market, clock = league
    service.start(spec())
    second = LeagueService(
        service.config_factory, market, service.directory, autostart_worker=False
    )
    with pytest.raises(RuntimeError, match="owns"):
        second.start(spec())
    assert service.snapshot()["status"] == "starting"
    second.shutdown()


def test_stop_during_background_warmup_returns_promptly_and_discards_late_fetch(tmp_path, cfg):
    clock = [AT + 180 * 60_000 + 3000]
    market = PublicMarket(clock)
    entered, release = threading.Event(), threading.Event()
    history = market.history

    def blocked_history(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return history(*args, **kwargs)

    market.history = blocked_history
    service = LeagueService(lambda: cfg, market, tmp_path / "league", clock_ms=lambda: clock[0])
    try:
        service.start(spec())
        assert entered.wait(2)
        assert service.stop()["status"] == "stopping"
        with pytest.raises(ValueError):
            service.start(spec())
        release.set()
        service._thread.join(2)
        assert service.snapshot()["status"] == "stopped"
        assert not service._last_end
        assert all(not row["events"] for row in service.detail()["strategies"])
    finally:
        release.set()
        service.shutdown()
