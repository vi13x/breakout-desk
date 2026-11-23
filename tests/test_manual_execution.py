"""Owner-click orchestration tests. All market, account and clock sources are fake."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import AT
from test_live_execution import TOKEN, Client, writes

from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis
from walt_breakout.manual_execution import ManualExecution
from walt_breakout.models import Quote, dec, jsonable


class Clock:
    def __init__(self):
        self.now = AT + 2_000

    def __call__(self):
        return self.now


class Controller:
    def __init__(self, clock, signal, cfg):
        self.clock, self.current_bar, self.cfg = clock, signal.end_ms, cfg
        self.validations, self.previews, self.opens = [], [], []

    def get_snapshot(self):
        return {"profile": "guarded"}

    def _config(self, profile):
        return self.cfg

    def validate_manual_source(self, signal):
        self.validations.append(signal)
        if self.current_bar != signal.end_ms:
            raise ValueError("Новая свеча")
        if self.clock() - signal.end_ms > self.cfg.feed.max_signal_age_ms:
            raise ValueError("Идея устарела")

    def preview_manual(self, signal, quote):
        self.previews.append((signal, quote))
        return SimpleNamespace(
            margin=dec("1.2"),
            quantity=dec(".012"),
            entry=dec(100),
            stop=signal.stop,
            target=signal.target,
            risk=dec(".012"),
        )

    def open_manual(self, signal, quote, **approval):
        self.opens.append((signal, quote, approval))
        return {"ok": True, "manual_approved": True}


class Live:
    def __init__(self, cfg, clock):
        self.config, self.clock = cfg, clock
        self.prepares, self.executes, self.cancels = [], [], []
        self.enabled = self.automatic = False
        self.on_prepare = lambda: None

    def snapshot(self):
        return {"enabled": self.enabled, "automatic": self.automatic}

    def prepare_open(self, *args, **kwargs):
        self.prepares.append((args, kwargs))
        self.on_prepare()
        return {
            "id": "broker-preview-" + str(len(self.prepares)),
            "amount": "1.2",
            "quantity": ".012",
            "reference": "100",
            "stop": args[2],
            "target": args[3],
            "estimated_risk": ".012",
            "expires_ms": self.clock() + 80_000,
            "warnings": [],
        }

    def execute(self, ident, **kwargs):
        self.executes.append((ident, kwargs))
        return {"ok": True}

    def cancel(self, ident):
        self.cancels.append(ident)
        return {"ok": True}


@pytest.fixture
def desk(cfg, signal):
    clock = Clock()
    signal = replace(
        signal,
        manual_only=True,
        quality=58,
        explanation=("Only one close; false breakout possible",),
    )
    controller, live = Controller(clock, signal, cfg), Live(cfg, clock)
    source = {"quote": Quote("SOL", clock(), dec("99.995"), dec("100.005"))}
    service = ManualExecution(
        controller, live, clock_ms=clock, quote_provider=lambda *_: source["quote"]
    )
    service.offer_event(
        {
            "type": "manual_candidate",
            "source_ready": True,
            "signal": jsonable(signal),
            "expires_ms": AT + 15_000,
        }
    )
    return SimpleNamespace(
        service=service, controller=controller, live=live, clock=clock, source=source, signal=signal
    )


def idea(desk):
    return desk.service.list()[0]["id"]


def test_preview_never_executes_and_explicit_confirmation_executes_once(desk):
    preview = desk.service.preview(idea(desk), "walt")
    assert len(desk.live.prepares) == 1 and not desk.live.executes
    assert not desk.controller.opens and not desk.controller.previews
    args = desk.live.prepares[0][1]
    assert args["manual_only"] is True and args["idea_id"]
    assert (
        args["manual_deadline_ms"] == desk.signal.end_ms + desk.live.config.feed.max_signal_age_ms
    )
    assert callable(args["manual_validator"])
    assert preview["manual_only"] and preview["warnings"]
    assert desk.service.confirm(preview["id"])["ok"]
    assert desk.live.executes == [("broker-preview-1", {"manual_approval": True})]
    assert desk.live.cancels == ["broker-preview-1"]
    with pytest.raises(ValueError):
        desk.service.confirm(preview["id"])
    assert len(desk.live.executes) == 1 and desk.service.list() == []


def test_paper_previews_and_opens_only_through_controller(desk):
    preview = desk.service.preview(idea(desk), "paper")
    assert len(desk.controller.previews) == 1 and not desk.controller.opens
    assert not desk.live.prepares and not desk.live.executes
    assert desk.service.confirm(preview["id"])["ok"]
    assert len(desk.controller.opens) == 1
    approval = desk.controller.opens[0][2]
    assert approval == {"request_id": preview["id"], "maximum_quantity": dec(".012")}
    assert not desk.live.executes and not desk.live.cancels


@pytest.mark.parametrize("flag", ["enabled", "automatic"])
def test_paper_preview_requires_real_execution_to_be_stopped(desk, flag):
    setattr(desk.live, flag, True)
    with pytest.raises(ValueError, match="остановите"):
        desk.service.preview(idea(desk), "paper")
    assert not desk.controller.previews and not desk.controller.opens


@pytest.mark.parametrize("stage", ["preview", "confirm"])
@pytest.mark.parametrize(
    "failure", ["new_bar", "expired", "stale_quote", "wide", "drift", "wrong_symbol"]
)
def test_preview_and_confirmation_recheck_market_and_source(desk, stage, failure):
    ident = idea(desk)
    if stage == "confirm":
        ident = desk.service.preview(ident)["id"]
    quote = desk.source["quote"]
    if failure == "new_bar":
        desk.controller.current_bar += 60_000
    elif failure == "expired":
        desk.clock.now += 90_000
    elif failure == "stale_quote":
        desk.source["quote"] = replace(
            quote, timestamp_ms=desk.clock() - desk.live.config.feed.max_quote_age_ms - 1
        )
    elif failure == "wide":
        desk.source["quote"] = replace(quote, bid=dec(99), ask=dec(101))
    elif failure == "drift":
        desk.source["quote"] = replace(quote, bid=dec("100.995"), ask=dec("101.005"))
    else:
        desk.source["quote"] = replace(quote, symbol="ETH")
    with pytest.raises(ValueError):
        desk.service.preview(ident) if stage == "preview" else desk.service.confirm(ident)
    assert not desk.live.executes and not desk.controller.opens
    if stage == "confirm":
        assert desk.live.cancels == ["broker-preview-1"]


@pytest.mark.parametrize("action", ["cancel", "clear", "expire"])
def test_pending_broker_preview_is_released_on_cleanup(desk, action):
    preview = desk.service.preview(idea(desk))
    if action == "cancel":
        desk.service.cancel(preview["id"])
    elif action == "clear":
        desk.service.clear()
    else:
        desk.clock.now = preview["expires_ms"]
        desk.service.list()
    assert desk.live.cancels == ["broker-preview-1"] and not desk.live.executes
    with pytest.raises(ValueError):
        desk.service.confirm(preview["id"])
    assert len(desk.live.cancels) == 1


def test_slow_venue_preview_cannot_revive_a_superseded_bar(desk):
    desk.live.on_prepare = lambda: setattr(desk.controller, "current_bar", AT + 60_000)
    with pytest.raises(ValueError, match="Новая свеча"):
        desk.service.preview(idea(desk))
    assert desk.live.cancels == ["broker-preview-1"] and not desk.live.executes


def test_only_valid_manual_candidate_events_are_offered_without_execution(desk):
    desk.service.clear()
    good = {"type": "manual_candidate", "source_ready": True, "signal": jsonable(desk.signal)}
    for update in [
        {"type": "signal"},
        {"source_ready": False},
        {"signal": jsonable(replace(desk.signal, manual_only=False))},
        {"signal": {"manual_only": True, "reference": "NaN"}},
    ]:
        desk.service.offer_event({**good, **update})
    assert desk.service.list() == [] and not desk.live.prepares and not desk.live.executes
    desk.service.offer_event(good)
    assert len(desk.service.list()) == 1 and not desk.live.prepares and not desk.live.executes


def test_an_idea_cannot_have_multiple_pending_previews(desk):
    ident = idea(desk)
    desk.service.preview(ident)
    with pytest.raises(ValueError, match="предыдущий"):
        desk.service.preview(ident)
    assert len(desk.live.prepares) == 1


def test_generic_live_execute_cannot_consume_a_manual_preview(cfg, tmp_path):
    cfg = replace(cfg, risk=replace(cfg.risk, manual_per_trade_pct=cfg.risk.per_trade_pct))
    client = Client()
    service = LiveExecution(client, tmp_path, cfg)
    try:
        service.enable("ВКЛЮЧИТЬ WALT")
        preview = service.prepare_open(
            "ETH",
            "long",
            "98",
            "106",
            manual_only=True,
            idea_id="manual-test",
            manual_deadline_ms=millis() + 15_000,
            manual_validator=lambda: None,
        )
        with pytest.raises(LiveBlocked, match="нажатию"):
            service.execute(preview["id"])
        assert preview["id"] in service._pending and not writes(client)
        service._automatic = True
        with pytest.raises(LiveBlocked, match="нажатию"):
            service.execute(
                preview["id"],
                automatic=True,
                policy_generation=service._generation,
                manual_approval=True,
            )
        service._automatic = False
        assert preview["id"] in service._pending and not writes(client)
        assert service.execute(preview["id"], manual_approval=True)["ok"]
        with pytest.raises(LiveBlocked):
            service.execute(preview["id"], manual_approval=True)
        assert len(writes(client)) == 1
    finally:
        service.shutdown()


@pytest.fixture
def timed_live(cfg, tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr("walt_breakout.live_execution.millis", clock)
    cfg = replace(cfg, risk=replace(cfg.risk, manual_per_trade_pct=cfg.risk.per_trade_pct))
    client = Client()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    try:
        yield service, client, clock
    finally:
        service.shutdown()


def test_manual_deadline_caps_server_preview_and_validator_stays_private(timed_live):
    service, client, clock = timed_live
    validations = []

    def source_validator():
        validations.append(clock())

    deadline = clock() + 4_000
    preview = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        manual_only=True,
        manual_deadline_ms=deadline,
        manual_validator=source_validator,
    )
    assert preview["expires_ms"] == deadline and validations == [clock()]
    assert service._pending[preview["id"]]["manual_validator"] is source_validator
    assert "manual_validator" not in json.dumps(preview)
    assert "manual_validator" not in json.dumps(service.snapshot())
    with service._db() as db:
        summaries = str(list(db.execute("SELECT summary FROM actions")))
    assert "manual_validator" not in summaries and TOKEN not in summaries
    assert not writes(client)


def test_slow_live_confirmation_cannot_execute_after_manual_deadline(timed_live):
    service, client, clock = timed_live
    deadline = clock() + 4_000
    preview = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        manual_only=True,
        manual_deadline_ms=deadline,
        manual_validator=lambda: None,
    )
    original = client.call

    def slow_market_read(name, args=None):
        result = original(name, args)
        if name == "perps_latest_rate":
            clock.now = deadline + 1
        return result

    client.call = slow_market_read
    with pytest.raises(LiveBlocked, match="истёк"):
        service.execute(preview["id"], manual_approval=True)
    assert clock() > deadline and not writes(client)
    assert preview["id"] not in service._pending
    assert service._limits(dec(5))["entries"] == 0


def test_live_rechecks_source_after_final_network_reads_without_holding_shared_lock(timed_live):
    service, client, clock = timed_live
    source = {"bar": 1, "validations": 0}

    def validate_source():
        source["validations"] += 1
        assert not service._lock._is_owned()
        if source["bar"] != 1:
            raise ValueError("Появилась новая свеча")

    preview = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        manual_only=True,
        manual_deadline_ms=clock() + 4_000,
        manual_validator=validate_source,
    )
    assert source["validations"] == 1
    original = client.call

    def next_bar_during_market_read(name, args=None):
        result = original(name, args)
        if name == "perps_latest_rate":
            source["bar"] = 2
        return result

    client.call = next_bar_during_market_read
    with pytest.raises(ValueError, match="новая свеча"):
        service.execute(preview["id"], manual_approval=True)
    assert source["validations"] == 2 and not writes(client)
    assert preview["id"] not in service._pending
    assert service._limits(dec(5))["entries"] == 0


def test_automatic_event_lane_ignores_manual_flag(cfg, tmp_path):
    client = Client()
    service = LiveExecution(client, tmp_path, cfg)
    try:
        # Mark only the local policy active; no account access or monitor starts.
        service._automatic = service._armed = True
        service.on_signal(
            {
                "type": "signal",
                "source_ready": True,
                "setup_blockers": [],
                "filters_enabled": True,
                "signal": {
                    "symbol": "ETH",
                    "side": "long",
                    "interval": "1m",
                    "end_ms": AT,
                    "manual_only": True,
                },
            }
        )
        assert not service._signals.qsize() and not writes(client)
        service.on_signal(
            {
                "type": "signal",
                "source_ready": True,
                "setup_blockers": [],
                "filters_enabled": True,
                "signal": {
                    "symbol": "ETH",
                    "side": "long",
                    "interval": "1m",
                    "end_ms": AT,
                    "manual_only": False,
                },
            }
        )
        assert service._signals.qsize() == 1 and not writes(client)
    finally:
        service.shutdown()
