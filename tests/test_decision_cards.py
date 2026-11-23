"""Decision cards join exact identities and cannot submit, repair, or invent trades."""

import copy
import json
import sqlite3
from dataclasses import asdict, replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from walt_breakout.decision_cards import (
    MAX_EVENTS,
    DecisionCards,
    capture_decision_context,
    decision_metadata,
    paper_card_id,
    signal_key_from_fields,
    walt_card_id,
)
from walt_breakout.engine import Engine
from walt_breakout.models import Candle, jsonable
from walt_breakout.store import Store

AT = 1_767_225_600_000


class Market:
    def __init__(self):
        self.calls = []
        self.rows = [
            {
                "time": AT // 1000 - 600 + i * 60,
                "open": 100,
                "high": 107,
                "low": 95,
                "close": 101,
                "volume": 10,
            }
            for i in range(14)
        ]
        self.error = None

    def history(self, symbol, interval, limit, *, select=True):
        self.calls.append((symbol, interval, limit, select))
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.rows)


class Live:
    def __init__(self):
        self.history = []
        self.calls = []

    def snapshot(self):
        return {"history": copy.deepcopy(self.history)}

    def call(self, *args):
        self.calls.append(args)
        raise AssertionError("Decision histories cannot execute venue operations")


@pytest.fixture
def cards(tmp_path):
    market, live = Market(), Live()
    service = DecisionCards(SimpleNamespace(data_dir=tmp_path), market, live)
    yield service
    assert not live.calls


def write_events(cards, rows, profile="pro"):
    path = cards.controller.data_dir / f"{profile}.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS events"
            "(id INTEGER PRIMARY KEY,timestamp_ms INTEGER,payload TEXT)"
        )
        connection.executemany(
            "INSERT INTO events(timestamp_ms,payload) VALUES(?,?)",
            [(stamp, json.dumps(jsonable(event))) for stamp, event in rows],
        )
    return path


def sample_context(cfg, signal, quote, account):
    candle = Candle(
        "SOL",
        "1m",
        AT - 60_000,
        AT,
        *map(Decimal, ("100", "101", "99", "100", "10")),
    )
    return capture_decision_context(
        cfg,
        signal,
        quote,
        account,
        {
            "1m": {"rsi": 57, "relative_volume": "1.7", "ready": True, "api_key": "secret-metrics"},
            "5m": {"score": 82},
        },
        AT + 5_000,
        source_ready=True,
        candles={"1m": [jsonable(candle)]},
    )


def lifecycle(signal, context=None):
    key = signal.key
    return [
        (
            AT,
            {
                "type": "signal",
                "signal_key": key,
                "signal": asdict(signal),
                "setup_blockers": [],
                "decision_context": context,
            },
        ),
        (
            AT + 5_000,
            {
                "type": "paper_open",
                "signal_key": key,
                "symbol": "SOL",
                "side": "long",
                "entry": "100",
                "quantity": ".01",
                "margin": "1",
                "risk": ".025",
                "entry_fee": ".001",
                "stop": "98",
                "target": "105",
                "opened_ms": AT + 5_000,
            },
        ),
        (
            AT + 65_000,
            {
                "type": "paper_close",
                "signal_key": key,
                "symbol": "SOL",
                "side": "long",
                "entry": "100",
                "exit": "105",
                "quantity": ".01",
                "opened_ms": AT + 5_000,
                "closed_ms": AT + 65_000,
                "entry_fee": ".001",
                "exit_fee": ".00105",
                "funding": ".00001",
                "gross_pnl": ".05",
                "net_pnl": ".04794",
                "reason": "take_profit",
            },
        ),
    ]


def test_exact_signal_key_joins_complete_paper_lifecycle_read_only(
    cards, cfg, signal, quote, account
):
    context = sample_context(cfg, signal, quote, account)
    path = write_events(cards, lifecycle(signal, context))
    before = path.read_bytes()
    result = cards.list({"source": "paper", "profile": "pro"})
    assert result["total"] == 1 and result["issues"] == []
    card = result["items"][0]
    assert card["id"] == paper_card_id("pro", signal.key)
    assert card["status"] == "closed" and card["strategy"] == "breakout"
    assert card["pnl"] == {"realized": "0.04794", "gross": "0.05", "basis": "paper_ledger"}
    assert card["costs"] == {"entry_fee": "0.001", "exit_fee": "0.00105", "funding": "0.00001"}
    assert [row["stage"] for row in card["timeline"]] == [
        "signal",
        "filters",
        "risk",
        "execution",
        "protection",
        "closed",
    ]
    assert card["conditions"][0]["passed"] is True
    assert card["context"]["config_fingerprint"] == context["config_fingerprint"]
    assert "candles" not in card["context"]
    detail = cards.detail(card["id"])
    assert len(detail["context"]["candles"]["1m"]) == 1
    assert detail["risk"]["estimated_risk"] == "0.025"
    assert path.read_bytes() == before and not cards.market.calls
    json.dumps(detail, allow_nan=False)


def test_legacy_skipped_event_links_by_its_exact_signal_string(cards, signal):
    write_events(
        cards,
        [
            (AT, {"type": "signal", "signal": asdict(signal), "setup_blockers": []}),
            (
                AT + 1,
                {
                    "type": "entry_skipped",
                    "signal": signal.key,
                    "reason": "below_minimum_under_risk_limit",
                },
            ),
        ],
    )
    card = cards.list({"profile": "pro"})["items"][0]
    assert card["status"] == "skipped" and card["id"] == paper_card_id("pro", signal.key)
    assert "минимума" in card["timeline"][-1]["detail"]
    assert "decision_context_not_recorded" in card["issues"]


def test_same_symbol_without_correlation_is_never_joined_to_another_trade(cards, signal):
    rows = lifecycle(signal)
    rows[-1][1].pop("signal_key")
    write_events(cards, rows)
    result = cards.list({"profile": "pro"})
    assert result["total"] == 2
    opened = next(row for row in result["items"] if row["status"] == "open")
    orphan = next(row for row in result["items"] if row["status"] == "closed")
    assert opened["pnl"]["realized"] is None
    assert "missing_correlation_key" in orphan["issues"] and orphan["signal"] is None


def test_same_symbol_different_signal_keys_and_profiles_stay_independent(cards, signal):
    second = replace(signal, end_ms=AT + 60_000)
    write_events(cards, lifecycle(signal)[:2] + lifecycle(second)[:1])
    write_events(cards, lifecycle(signal)[:1], "isolated")
    all_cards = cards.list({"source": "paper"})
    assert all_cards["total"] == 3
    assert len({card["id"] for card in all_cards["items"]}) == 3
    assert cards.list({"source": "paper", "profile": "isolated"})["total"] == 1


def test_contradictory_identity_cannot_attach_foreign_symbol_or_side(cards, signal):
    events = lifecycle(signal)
    events[1][1]["symbol"] = "BTC"
    events[2][1]["side"] = "short"
    write_events(cards, events)
    result = cards.list({"source": "paper", "profile": "pro"})
    assert result["total"] == 1 and result["items"][0]["status"] == "signal"
    assert result["issues"] == [{"code": "invalid_paper_events", "profile": "pro", "count": 2}]


@pytest.mark.parametrize(
    "state", ["prepared", "executing", "submitted", "uncertain", "unknown", "cancelled"]
)
def test_unconfirmed_walt_states_never_imply_fill_or_realized_profit(cards, state):
    cards.live.history = [
        {
            "id": "request-123",
            "created_ms": AT,
            "state": state,
            "symbol": "SOL",
            "side": "long",
            "kind": "open",
            "reference": "100",
            "stop": "98",
            "target": "105",
            "net_pnl": "1000",
            "realized_pnl": "1000",
        }
    ]
    card = cards.list({"source": "walt", "profile": "pro"})["items"][0]
    assert card["id"] == walt_card_id("request-123")
    assert card["status"] == state and card["execution"]["filled"] is False
    assert card["execution"]["price"] is None and card["pnl"]["realized"] is None
    assert not any(row["status"] == "confirmed" for row in card["timeline"])
    assert "walt_realized_pnl_unavailable" in card["issues"]


@pytest.mark.parametrize(
    "kind,stage,filled",
    [("open", "execution", True), ("close", "closed", True), ("protection", "protection", False)],
)
def test_confirmed_walt_operation_is_typed_without_inventing_timestamp_or_prices(
    cards, kind, stage, filled
):
    cards.live.history = [
        {
            "id": "operation",
            "created_ms": AT,
            "state": "confirmed",
            "kind": kind,
            "symbol": "SOL",
            "side": "long",
        }
    ]
    card = cards.list({"source": "walt"})["items"][0]
    assert card["execution"]["filled"] is filled
    assert card["timeline"][-1]["stage"] == stage
    assert card["timeline"][-1]["timestamp_ms"] is None
    assert "confirmation_timestamp_unknown" in card["issues"]
    assert card["pnl"]["realized"] is None


def test_walt_metadata_survives_whitelist_with_exact_signal_and_context(
    cards, cfg, signal, quote, account
):
    context = sample_context(cfg, signal, quote, account)
    metadata = decision_metadata(jsonable(signal), context)
    cards.live.history = [
        {
            "id": "walt-123",
            "created_ms": AT + 1,
            "confirmed_ms": AT + 10,
            "state": "confirmed",
            "kind": "open",
            "symbol": "SOL",
            "side": "long",
            **metadata,
        }
    ]
    card = cards.detail(walt_card_id("walt-123"))
    assert card["strategy"] == "breakout" and card["signal"]["end_ms"] == AT
    assert card["context"]["parameters"]["lookback"] == cfg.strategy.lookback
    assert card["timeline"][0]["stage"] == "signal"
    assert card["timeline"][-1]["timestamp_ms"] == AT + 10
    assert "signal_context_not_recorded" not in card["issues"]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        True,
        [],
        {},
        {"side": []},
        {"symbol": "SOL", "side": [], "interval": "1m", "end_ms": AT},
        {"symbol": "SOL", "side": "long", "interval": {}, "end_ms": AT},
    ],
)
def test_invalid_signal_metadata_is_empty_and_does_not_raise(raw):
    assert decision_metadata(raw, {"access_token": "secret"}) == {}
    assert signal_key_from_fields(raw) is None


def test_secret_payloads_and_freeform_errors_do_not_escape_allowlist(
    cards, cfg, signal, quote, account
):
    context = sample_context(cfg, signal, quote, account)
    context.update(access_token="secret-top", url="secret-url", notes="secret-notes")
    context["parameters"]["api_key"] = "secret-parameters"
    context["quote"]["authorization"] = "secret-quote"
    event = lifecycle(signal, context)[0][1]
    event.update(
        access_token="secret-event", explanation=["secret-explanation"], raw={"token": "secret-raw"}
    )
    write_events(
        cards,
        [
            (AT, event),
            (
                AT + 1,
                {
                    "type": "entry_skipped",
                    "symbol": "SOL",
                    "signal_key": signal.key,
                    "reason": "secret-reason",
                },
            ),
        ],
    )
    cards.live.history = [
        {
            "id": "request-secret-internal",
            "created_ms": AT,
            "symbol": "SOL",
            "side": "long",
            "state": "submitted",
            "kind": "open",
            "risk": {"token": "secret-risk"},
            "warnings": ["secret-warning"],
            "confirmationToken": "secret-confirmation",
        }
    ]
    public = json.dumps(cards.list())
    assert "secret" not in public
    assert "request-secret-internal" not in public
    card = cards.detail(paper_card_id("pro", signal.key))
    assert "secret" not in json.dumps(card)


def test_corrupt_ledger_is_isolated_and_errors_do_not_leak_paths(cards, signal):
    write_events(cards, lifecycle(signal)[:1], "pro")
    (cards.controller.data_dir / "guarded.sqlite3").write_bytes(b"not-a-database-secret")
    result = cards.list()
    assert result["total"] == 1
    assert {"code": "paper_ledger_unavailable", "profile": "guarded"} in result["issues"]
    assert str(cards.controller.data_dir) not in json.dumps(result)


def test_invalid_json_and_unhashable_values_cannot_disable_valid_history(cards, signal):
    path = write_events(cards, lifecycle(signal)[:1])
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO events(timestamp_ms,payload) VALUES(?,?)",
            [
                (AT, "{bad"),
                (AT, '{"type":[]}'),
                (AT, '{"type":"signal","signal":{"symbol":"SOL","side":[],"interval":"1m"}}'),
            ],
        )
    result = cards.list({"profile": "pro"})
    assert result["total"] == 1
    assert any(issue["code"] == "invalid_paper_events" for issue in result["issues"])


def test_event_window_is_bounded_and_marked(cards, monkeypatch):
    monkeypatch.setattr("walt_breakout.decision_cards.MAX_EVENTS", 5)
    write_events(
        cards,
        [
            (AT + i, {"type": "paper_close", "symbol": "SOL", "side": "long", "net_pnl": "0"})
            for i in range(7)
        ],
    )
    result = cards.list({"source": "paper", "profile": "pro"})
    assert result["total"] == 5
    assert {"code": "paper_window_limited", "profile": "pro", "limit": 5} in result["issues"]
    assert MAX_EVENTS == 10_000


def test_filtering_pagination_and_utc_dates_are_deterministic(cards, signal):
    write_events(cards, lifecycle(signal))
    other = replace(signal, symbol="ETH", side="short", end_ms=AT + 120_000)
    write_events(cards, [(AT + 120_000, {"type": "signal", "signal": asdict(other)})])
    result = cards.list({"source": "paper", "profile": "pro"}, limit=1)
    assert result["total"] == 2 and result["items"][0]["symbol"] == "ETH"
    assert cards.list({"profile": "pro"}, limit=1, offset=1)["items"][0]["symbol"] == "SOL"
    assert (
        cards.list(
            {
                "symbol": "SOL",
                "status": "closed",
                "side": "long",
                "strategy": "breakout",
                "date_from": "2026-01-01",
                "date_to": "2026-01-01",
            }
        )["total"]
        == 1
    )
    assert cards.list({"date_from": "2026-01-02"})["total"] == 0


@pytest.mark.parametrize(
    "filters",
    [
        {"profile": "../outside"},
        {"source": []},
        {"side": {}},
        {"token": "secret"},
        {"date_from": "2026-99-99"},
        {"date_from": "2026-01-02", "date_to": "2026-01-01"},
    ],
)
def test_invalid_filters_reject_before_any_history_read(cards, filters):
    with pytest.raises(ValueError):
        cards.list(filters)
    assert not cards.market.calls


def test_id_validation_never_turns_a_card_identifier_into_a_file_path(cards):
    for ident in ("../pro.sqlite3", "/etc/passwd", {}, [], "dc-paper-pro-" + "g" * 24):
        with pytest.raises(ValueError):
            cards.detail(ident)
    assert not list(cards.controller.data_dir.iterdir())


def test_chart_is_explicit_public_history_with_actual_levels_and_paper_markers(cards, signal):
    write_events(cards, lifecycle(signal))
    ident = paper_card_id("pro", signal.key)
    assert not cards.market.calls
    chart = cards.chart(ident)
    assert cards.market.calls == [("SOL", "1m", 500, False)]
    assert len(chart["candles"]) == 14
    assert {marker["kind"] for marker in chart["markers"]} == {"signal", "entry", "exit"}
    assert chart["levels"]["entry"] == "100" and chart["levels"]["exit"] == "105"
    assert "public_chart_not_venue_execution" in chart["issues"]
    assert all(
        marker["time"] in {row["time"] for row in chart["candles"]} for marker in chart["markers"]
    )


def test_chart_outside_window_has_no_fabricated_markers(cards, signal):
    write_events(cards, lifecycle(signal))
    for candle in cards.market.rows:
        candle["time"] += 86_400
    chart = cards.chart(paper_card_id("pro", signal.key))
    assert chart["markers"] == [] and "decision_outside_chart_window" in chart["issues"]


def test_unknown_interval_and_history_failure_return_typed_issues(cards, signal):
    write_events(
        cards,
        [(AT, {"type": "paper_open", "symbol": "SOL", "side": "long", "signal_key": "legacy-key"})],
    )
    orphan = cards.chart(paper_card_id("pro", "legacy-key"))
    assert orphan["candles"] == [] and orphan["issues"] == ["interval_not_recorded"]
    assert not cards.market.calls
    write_events(cards, lifecycle(signal)[:1])
    cards.market.error = RuntimeError("secret-endpoint-credentials")
    result = cards.chart(paper_card_id("pro", signal.key))
    assert result["issues"] == ["public_history_unavailable"]
    assert "secret" not in json.dumps(result)


def test_capture_contains_only_closed_bounded_candles(cfg, signal, quote, account):
    rows = [
        jsonable(
            Candle(
                "SOL",
                "1m",
                AT - 60_000,
                AT,
                *map(Decimal, ("100", "101", "99", "100", "10")),
            )
        )
    ]
    future = {**rows[0], "start_ms": AT + 60_000, "end_ms": AT + 120_000}
    captured = capture_decision_context(
        cfg, signal, quote, account, {}, AT, source_ready=True, candles={"1m": rows + [future]}
    )
    assert len(captured["candles"]["1m"]) == 1
    assert "state_path" not in json.dumps(captured) and "secret" not in json.dumps(captured)
    too_large = capture_decision_context(
        cfg, signal, quote, account, {}, AT, source_ready=True, candles={"1m": rows * 81}
    )
    assert too_large["candles"]["1m"] == []


def test_engine_snapshot_failure_is_passive_and_open_close_share_exact_key(
    cfg, signal, quote, account, monkeypatch
):
    store = Store(cfg.state_path, cfg.state_identity, account)
    emitted = []
    try:
        engine = Engine(cfg, store, emitted.append)
        engine.ready = True
        engine.quotes["SOL"] = quote

        def unavailable(*args, **kwargs):
            raise RuntimeError("private snapshot error")

        monkeypatch.setattr("walt_breakout.engine.capture_decision_context", unavailable)
        engine.on_signal(signal, AT)
        opened = next(row for row in emitted if row["type"] == "paper_open")
        assert opened["signal_key"] == signal.key and opened["opened_ms"] == AT
        assert engine.account.positions["SOL"].signal_key == signal.key
        recorded_signal = next(row for row in emitted if row["type"] == "signal")
        assert recorded_signal["decision_context"] == {
            "schema_version": 1,
            "captured_ms": AT,
            "capture_failed": True,
        }
        closed = engine.broker.close_at(
            engine.account, "SOL", signal.target, AT + 60_000, "take_profit"
        )
        assert closed["signal_key"] == opened["signal_key"]
    finally:
        store.close()


def test_engine_records_snapshot_at_decision_without_changing_account_or_config(
    cfg, signal, quote, account
):
    original = copy.deepcopy(cfg)
    store = Store(cfg.state_path, cfg.state_identity, account)
    emitted = []
    try:
        engine = Engine(cfg, store, emitted.append)
        engine.ready = True
        engine.quotes["SOL"] = quote
        engine.on_signal(signal, AT)
        event = next(row for row in emitted if row["type"] == "signal")
        context = event["decision_context"]
        assert context["schema_version"] == 1 and "capture_failed" not in context
        assert context["captured_ms"] == AT and context["source_ready"] is True
        assert context["account"]["open_positions"] == 0
        assert context["quote"]["timestamp_ms"] == AT
        assert context["parameters"]["lookback"] == cfg.strategy.lookback
        assert len(context["config_fingerprint"]) == 64
        assert engine.config == original and len(engine.account.positions) == 1
        assert event["signal_key"] == signal.key
    finally:
        store.close()


def test_unavailable_walt_snapshot_does_not_hide_readable_paper_history(cards, signal):
    write_events(cards, lifecycle(signal)[:1])
    cards.live.snapshot = lambda: None
    result = cards.list()
    assert result["total"] == 1
    assert {"code": "walt_history_unavailable"} in result["issues"]


def test_id_helpers_are_deterministic_scoped_and_reject_invalid_input(signal):
    assert paper_card_id("pro", signal.key) != paper_card_id("isolated", signal.key)
    assert paper_card_id("pro", signal.key) == paper_card_id("pro", signal.key)
    assert walt_card_id(123) == walt_card_id("123")
    assert signal_key_from_fields(jsonable(signal)) == signal.key
    for profile, key in (("../guarded", signal.key), ("pro", None), ("pro", "x" * 257)):
        with pytest.raises(ValueError):
            paper_card_id(profile, key)
    for request in (True, {}, [], "x" * 129, "line\nbreak"):
        with pytest.raises(ValueError):
            walt_card_id(request)


def test_chart_rejects_nonfinite_duplicates_and_invalid_ohlc_without_fake_prices(cards, signal):
    write_events(cards, lifecycle(signal)[:1])
    original = copy.deepcopy(cards.market.rows)
    cards.market.rows += [original[0], {**original[1], "high": "NaN"}, {**original[2], "low": 102}]
    chart = cards.chart(paper_card_id("pro", signal.key))
    assert len(chart["candles"]) == len(original)
    assert chart["issues"].count("invalid_public_candles") == 1
    assert all(row["close"] == "101" for row in chart["candles"])


def test_walt_signal_mismatch_is_disclosed_and_cannot_change_operation_symbol(cards, signal):
    cards.live.history = [
        {
            "id": "mismatch",
            "created_ms": AT,
            "state": "submitted",
            "symbol": "BTC",
            "side": "long",
            "kind": "open",
            "signal": jsonable(signal),
        }
    ]
    card = cards.detail(walt_card_id("mismatch"))
    assert card["symbol"] == "BTC" and card["signal"] is None
    assert "signal_context_mismatch" in card["issues"]


def test_adaptive_evidence_is_structured_and_survives_repeated_metadata_sanitization(cards, signal):
    selected = replace(
        signal,
        strategy="trend_pullback",
        quality=90,
        explanation=(
            "adaptive:auto_adaptive",
            "scenario:trend_pullback",
            "regime:trend",
            "quality:90/100; family_score:87.5",
            "private-arbitrary-note",
        ),
    )
    once = decision_metadata(jsonable(selected))
    twice = decision_metadata(once["signal"])
    evidence = {
        "engine": "auto_adaptive",
        "scenario": "trend_pullback",
        "regime": "trend",
        "quality": 90,
        "family_score": "87.5",
    }
    assert once["signal"]["adaptive"] == twice["signal"]["adaptive"] == evidence
    assert "private-arbitrary-note" not in json.dumps(twice)
    write_events(cards, lifecycle(selected))
    card = cards.detail(paper_card_id("pro", selected.key))
    assert card["adaptive"] == evidence
    assert any(row["title"] == "Автоматический адаптивный отбор" for row in card["timeline"])
    assert any(
        row["name"] == "adaptive_quality" and row["passed"] is True for row in card["conditions"]
    )


@pytest.mark.parametrize(
    "bad_line",
    [
        "scenario:private-token",
        "regime:private-token",
        "quality:90/100; family_score:private-token",
    ],
)
def test_unknown_or_contradictory_adaptive_prefixes_are_not_copied(signal, bad_line):
    lines = [
        "adaptive:auto_adaptive",
        "scenario:trend_pullback",
        "regime:trend",
        "quality:90/100; family_score:90",
    ]
    prefix = bad_line.partition(":")[0] + ":"
    lines = [bad_line if line.startswith(prefix) else line for line in lines]
    raw = jsonable(replace(signal, strategy="trend_pullback", quality=90, explanation=tuple(lines)))
    public = decision_metadata(raw)
    assert "adaptive" not in public["signal"]
    assert "private-token" not in json.dumps(public)


def test_manual_idea_is_not_relabelled_as_adaptive_automatic_execution(signal):
    raw = jsonable(
        replace(
            signal,
            strategy="trend_pullback",
            quality=90,
            manual_only=True,
            explanation=("adaptive:auto_adaptive", "scenario:trend_pullback", "regime:trend"),
        )
    )
    public = decision_metadata(raw)
    assert public["signal"]["manual_only"] is True
    assert "adaptive" not in public["signal"]


def test_structured_adaptive_record_drops_unknown_keys_and_rejects_scenario_mismatch(signal):
    raw = jsonable(replace(signal, strategy="trend_pullback", quality=90))
    raw["adaptive"] = {
        "engine": "auto_adaptive",
        "scenario": "trend_pullback",
        "regime": "trend",
        "quality": 90,
        "access_token": "private-secret",
        "notes": "private-secret",
    }
    public = decision_metadata(raw)
    assert public["signal"]["adaptive"]["engine"] == "auto_adaptive"
    assert "private-secret" not in json.dumps(public)
    raw["adaptive"]["scenario"] = "failed_breakout"
    assert "adaptive" not in decision_metadata(raw)["signal"]
