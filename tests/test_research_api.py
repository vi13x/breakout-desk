"""Native bridge research routes and parameter edits remain execution-free."""

import copy
import json
import shutil
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from walt_breakout.desktop_core import DesktopController
from walt_breakout.strategy_preferences import StrategyParameterStore
from walt_breakout.terminal import TerminalApi

ROOT = Path(__file__).resolve().parents[1]


class InertVenue:
    def __init__(self):
        self.calls = []

    def snapshot(self):
        return {"connected": False, "trading_scope": False, "status": "disconnected"}

    def call(self, name, args=None):
        self.calls.append((name, args))
        raise AssertionError("Research and strategy edits must not request venue operations")

    def disconnect(self):
        pass


class InertWorkbench:
    METHODS = {
        "analytics",
        "export_trades",
        "journal_save",
        "submit_lab",
        "lab_snapshot",
        "lab_export",
        "risk_scenario",
        "stress",
        "portfolio",
        "data_quality",
        "correlations",
    }

    def __init__(self, controller, market, live, *, emit=None):
        self.calls = []
        self.error = None
        self.services = {
            "journal": SimpleNamespace(list_entries=lambda *args: self.record("notes", *args)),
            "lab": SimpleNamespace(cancel=lambda *args: self.record("cancel", *args)),
        }

    def record(self, name, *args):
        self.calls.append((name, copy.deepcopy(args)))
        if self.error is not None:
            raise self.error
        return {"method": name, "arguments": copy.deepcopy(args)}

    def __getattr__(self, name):
        if name not in self.METHODS:
            raise AttributeError(name)
        return lambda *args: self.record(name, *args)

    def require(self, name):
        return self.services[name]

    def shutdown(self):
        pass


@pytest.fixture
def api(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    controller = DesktopController(tmp_path)
    # These cases edit breakout parameters, so select that strategy explicitly.
    # A new installation deliberately starts with the adaptive selection instead.
    controller.trading_preferences.save_policy({"strategy_mode": "breakout"})
    market = SimpleNamespace(snapshot=lambda: {"catalog": [], "tickers": {}}, stop=lambda: None)
    venue = InertVenue()
    monkeypatch.setattr("walt_breakout.terminal.Workbench", InertWorkbench)
    terminal = TerminalApi(controller=controller, market=market, walt=venue)
    yield terminal
    controller._snapshot["running"] = False
    terminal._closed = False
    terminal._shutdown()
    assert venue.calls == []


@pytest.mark.parametrize(
    "endpoint,arguments,backend,forwarded",
    [
        (
            "research_analytics",
            ({"profile": "pro", "side": "long"},),
            "analytics",
            ({"profile": "pro", "side": "long"},),
        ),
        ("research_export", ({"symbol": "BTC"},), "export_trades", ({"symbol": "BTC"},)),
        (
            "research_note",
            ("paper:pro:4", {"notes": "Review"}, 2),
            "journal_save",
            ("paper:pro:4", {"notes": "Review"}, 2),
        ),
        ("research_notes", ({"tag": "review"}, 15, 30), "notes", ({"tag": "review"}, 15, 30)),
        (
            "research_lab_start",
            ({"source": "csv", "symbol": "BTC"}, "csv"),
            "submit_lab",
            ({"source": "csv", "symbol": "BTC"}, "csv"),
        ),
        ("research_lab_status", ("job-1",), "lab_snapshot", ("job-1",)),
        ("research_lab_cancel", ("job-1",), "cancel", ("job-1",)),
        ("research_lab_export", ("job-1",), "lab_export", ("job-1",)),
        ("research_risk", ({"capital": "5"},), "risk_scenario", ({"capital": "5"},)),
        (
            "research_stress",
            ({"runs": 100}, {"side": "short"}),
            "stress",
            ({"runs": 100}, {"side": "short"}),
        ),
        ("research_quality", (), "data_quality", ()),
        ("research_correlations", (["BTC", "ETH"], 120), "correlations", (["BTC", "ETH"], 120)),
    ],
)
def test_research_routes_forward_only_to_local_services(
    api, endpoint, arguments, backend, forwarded
):
    result = getattr(api, endpoint)(*arguments)
    assert result == {"ok": True, "result": {"method": backend, "arguments": forwarded}}
    assert api._workbench.calls == [(backend, forwarded)]
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]


def test_portfolio_route_uses_consistent_snapshots_without_fetching_venue_account(api):
    result = api.research_portfolio("walt")
    assert result["ok"] and result["result"]["method"] == "portfolio"
    mode, exchange, bot, live, market = result["result"]["arguments"]
    assert mode == "walt" and exchange["positions"] == {"paper": [], "walt": []}
    assert bot["profile"] == "guarded" and live["account"]["available"] is None
    assert market == {"catalog": [], "tickers": {}}


@pytest.mark.parametrize(
    "error", [OSError("private access-token"), RuntimeError("private access-token")]
)
def test_research_system_errors_do_not_expose_private_details(api, error):
    api._workbench.error = error
    result = api.research_analytics()
    assert result["ok"] is False and "private access-token" not in json.dumps(result)
    assert "result" not in result


def test_research_validation_is_visible_and_shutdown_rejects_before_backend_call(api):
    api._workbench.error = ValueError("Выберите 2–4 рынка")
    assert api.research_correlations(["BTC"])["message"] == "Выберите 2–4 рынка"
    api._workbench.calls.clear()
    api._closed = True
    assert api.research_analytics()["ok"] is False
    assert not api._workbench.calls


def test_strategy_read_is_lazy_and_editor_uses_profile_defaults_before_override(api):
    controller = api._controller
    controller._snapshot["profile"] = "pro"
    cfg = controller._config("pro", apply_strategy_parameters=False)
    initial = api.strategy_parameters("breakout")
    assert initial["ok"] and initial["result"]["revision"] == 0
    assert initial["result"]["profile"] == "pro" and initial["result"]["editable"]
    assert initial["result"]["defaults"]["min_atr_pct"] == str(cfg.strategy.min_atr_pct)
    assert not controller.strategy_preferences.path.exists()
    saved = api.save_strategy_parameters("breakout", {"lookback": 37}, 0)
    assert saved["ok"] and saved["result"]["revision"] == 1
    current = api.strategy_parameters("breakout")["result"]
    assert current["parameters"]["lookback"] == 37
    assert current["defaults"]["lookback"] == cfg.strategy.lookback
    assert controller._config("pro").strategy.lookback == 37
    assert controller._config("pro", apply_strategy_parameters=False).strategy == cfg.strategy


def test_strategy_save_reset_cas_preserves_risk_identity_and_does_not_enable_live(api):
    controller = api._controller
    original = controller._config("guarded")
    risk = asdict(original.risk)
    live_risk = api._live.config.risk
    assert api.save_strategy_parameters("breakout", {"lookback": 38}, 0)["ok"]
    saved_bytes = controller.strategy_preferences.path.read_bytes()
    stale = api.save_strategy_parameters("breakout", {"lookback": 39}, 0)
    assert stale["ok"] is False and controller.strategy_preferences.path.read_bytes() == saved_bytes
    assert api.reset_strategy_parameters("breakout", 0)["ok"] is False
    reset = api.reset_strategy_parameters("breakout", 1)
    assert reset["ok"] and reset["result"]["revision"] == 2
    assert reset["result"]["overridden"] is False
    assert reset["result"]["parameters"]["lookback"] == original.strategy.lookback
    assert api.save_strategy_parameters("breakout", {"lookback": 40}, 0)["ok"] is False
    final = api.save_strategy_parameters("breakout", {"lookback": 40}, 2)
    assert final["ok"] and final["result"]["revision"] == 3
    changed = controller._config("guarded")
    assert changed.state_identity == original.state_identity and asdict(changed.risk) == risk
    assert api._live.config.strategy.lookback == 40 and api._live.config.risk == live_risk
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
    restored = StrategyParameterStore(controller.strategy_preferences.path)
    assert restored.get("breakout", original.strategy)["parameters"]["lookback"] == 40


@pytest.mark.parametrize("active", ["running", "live", "starting", "closing"])
def test_strategy_writes_are_rejected_while_active_or_shutting_down(api, active):
    path = api._controller.strategy_preferences.path
    if active == "running":
        api._controller._snapshot["running"] = True
    elif active == "live":
        api._live._armed = True
    elif active == "starting":
        api._autobot_lock.acquire()
    else:
        api._closed = True
    try:
        assert api.save_strategy_parameters("breakout", {"lookback": 40}, 0)["ok"] is False
        assert api.reset_strategy_parameters("breakout", 0)["ok"] is False
        assert not path.exists()
    finally:
        if active == "starting":
            api._autobot_lock.release()


def test_strategy_invalid_patch_is_atomic_and_never_copies_credentials(api):
    store = api._controller.strategy_preferences
    assert api.save_strategy_parameters("breakout", {"lookback": 38}, 0)["ok"]
    before = store.path.read_bytes()
    result = api.save_strategy_parameters("breakout", {"api_key": "secret-do-not-copy"}, 1)
    assert result["ok"] is False and "secret-do-not-copy" not in json.dumps(result)
    assert store.path.read_bytes() == before
    assert api.strategy_parameters("unknown")["ok"] is False
