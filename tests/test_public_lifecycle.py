"""Production-facing lifecycle over real policy stores and an inert Walt transport."""

import copy
import json
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_live_exchange import put_position
from test_live_execution import Client, writes

from walt_breakout.desktop_core import DesktopController
from walt_breakout.executor_state import ExecutorState
from walt_breakout.terminal import TerminalApi

ROOT = Path(__file__).resolve().parents[1]


class MemorySecrets:
    def __init__(self):
        self.value = None

    def load(self):
        return copy.deepcopy(self.value)

    def save(self, value):
        self.value = copy.deepcopy(value)

    def status(self):
        return {"auto_resume_available": True}


class Controller(DesktopController):
    def __init__(self, root):
        super().__init__(root)
        self.start_calls = []

    def start(self, profile, telegram_enabled=False, *args):
        self.start_calls.append(profile)
        self._snapshot.update(running=True, profile=profile)
        return True

    def stop(self):
        self._snapshot["running"] = False
        return True


class OfflineWalt(Client):
    def __init__(self):
        super().__init__()
        self.grant = "offline-verified-grant-0123456789abcdef"
        self.connected = True
        self.secure = True
        self.interactive_connect_calls = []
        self.before_readiness = lambda: None
        self.before_balance = lambda: None
        self._thread = None

    def snapshot(self):
        return {
            **super().snapshot(),
            "connected": self.connected,
            "authorization_binding": self.grant,
            "secret_storage": {"auto_resume_available": self.secure},
        }

    def call(self, name, args=None):
        if name == "perps_readiness":
            self.before_readiness()
        if name == "balance_get":
            self.before_balance()
        return super().call(name, args)

    def disconnect(self):
        self.connected = False

    def connect(self, trading=False):
        self.interactive_connect_calls.append(trading)
        raise OSError("An unattended test must not start interactive authorization")


@pytest.fixture
def make_terminal(tmp_path):
    created = []

    def make(*, corrupt_policy=False):
        folder = tmp_path / f"terminal-{len(created)}"
        shutil.copytree(ROOT / "config", folder / "config")
        if corrupt_policy:
            directory = folder / "data" / "desktop"
            directory.mkdir(parents=True)
            (directory / "trading-preferences.json").write_text(
                "{broken-private-policy", encoding="utf-8"
            )
        controller, walt = Controller(folder), OfflineWalt()
        market = SimpleNamespace(
            snapshot=lambda: {"catalog": [], "tickers": {}, "connection_status": "idle"},
            stop=lambda: None,
        )
        api = TerminalApi(controller=controller, walt=walt, market=market)
        api._executor_state = ExecutorState(
            controller.data_dir / "executor-policy.json", secret_store=MemorySecrets()
        )
        created.append(api)
        return api, controller, walt

    yield make
    for api in created:
        api._controller._snapshot["running"] = False
        api._shutdown()


def wait_start(api):
    deadline = time.monotonic() + 3
    while api._autobot_lock.locked() and time.monotonic() < deadline:
        threading.Event().wait(0.005)
    assert not api._autobot_lock.locked(), "inert start did not finish"


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        threading.Event().wait(0.005)
    assert predicate(), "inert lifecycle worker did not finish"


def preview(api):
    api._live.refresh()
    result = api.autobot_preview()
    assert result["ok"], result
    return result["preview"]


def test_risk_profile_save_select_reset_are_cas_and_never_start_trading(make_terminal):
    api, controller, walt = make_terminal()
    initial = api.risk_profiles()["result"]
    assert initial["policy_valid"] and initial["profile_id"] == "low"
    saved = api.save_risk_profile(
        "medium", {"risk": {"max_entries_per_day": 7}}, initial["revision"]
    )
    assert saved["ok"], saved
    assert saved["result"]["profile_id"] == "low"
    selected = api.select_risk_profile("medium", saved["result"]["revision"])
    assert selected["ok"] and selected["result"]["risk"]["max_entries_per_day"] == 7
    before = api._trading_preferences.path.read_bytes()
    stale = api.reset_risk_profile("medium", initial["revision"])
    assert not stale["ok"] and api._trading_preferences.path.read_bytes() == before
    reset = api.reset_risk_profile("medium", selected["result"]["revision"])
    assert reset["ok"] and reset["result"]["risk"]["max_entries_per_day"] != 7
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
    assert not controller.start_calls and not walt.calls


def test_corrupt_policy_bootstrap_is_readable_but_manual_entry_is_blocked(make_terminal):
    api, controller, walt = make_terminal(corrupt_policy=True)
    state = api.bootstrap()
    assert not state["trading_settings"]["policy_valid"]
    assert "broken-private-policy" not in json.dumps(state)
    assert not api._live.snapshot()["automatic"] and not controller.start_calls
    api._live.enable("ВКЛЮЧИТЬ WALT")
    before = len(walt.calls)
    result = api.exchange_preview(
        {
            "mode": "walt",
            "action": "open",
            "symbol": "ETH",
            "side": "long",
            "stop": "98",
            "target": "106",
        }
    )
    assert not result["ok"] and len(walt.calls) == before
    assert not writes(walt)


def test_corrupt_policy_can_still_read_and_prepare_a_risk_reducing_close(make_terminal):
    api, controller, walt = make_terminal(corrupt_policy=True)
    put_position(walt)
    api._live.enable("ВКЛЮЧИТЬ WALT")
    assert len(api.get_state()["live"]["account"]["positions"]) == 1
    result = api.exchange_preview({"mode": "walt", "action": "close", "symbol": "ETH"})
    assert result["ok"] and result["preview"]["kind"] == "close"
    assert not writes(walt) and not controller.start_calls


def test_public_start_requires_an_explicit_current_preview(make_terminal):
    api, controller, walt = make_terminal()
    assert not api.start_autobot()["ok"]
    assert not api._autobot_lock.locked()
    assert not controller.start_calls and not writes(walt)


def test_start_approval_is_one_use_and_never_places_an_order(make_terminal):
    api, controller, walt = make_terminal()
    approval = preview(api)
    assert approval["account_binding"] == walt.grant
    assert approval["policy"]["profile_id"] == "low"
    assert not controller.start_calls and not writes(walt)
    result = api.start_autobot(approval["id"])
    assert result["ok"], result
    wait_start(api)
    assert api._live.snapshot()["automatic"] and controller.start_calls == ["pro"]
    assert not api.start_autobot(approval["id"])["ok"]
    assert controller.start_calls == ["pro"] and not writes(walt)


@pytest.mark.parametrize("change", ["expiry", "policy", "grant"])
def test_changed_or_expired_start_approval_cannot_arm_an_executor(make_terminal, change):
    api, controller, walt = make_terminal()
    approval = preview(api)
    if change == "expiry":
        api._start_approvals[approval["id"]]["expires_ms"] = 0
    elif change == "policy":
        revision = api._trading_preferences.get()["revision"]
        api._trading_preferences.select_profile("high", revision)
    else:
        walt.grant = "another-offline-verified-grant-0123456789"
    assert not api.start_autobot(approval["id"])["ok"]
    assert not api._live.snapshot()["automatic"] and not controller.start_calls
    assert not writes(walt)


def test_unknown_grant_cannot_mint_a_start_approval_and_account_id_is_not_invented(make_terminal):
    api, controller, walt = make_terminal()
    api._live.refresh()
    identity = api._live.snapshot()["account_identity"]
    assert identity["verified"] is False and identity["id"] is None
    walt.grant = None
    result = api.autobot_preview()
    assert not result["ok"]
    assert not controller.start_calls and not writes(walt)


@pytest.mark.parametrize("change", ["grant_in_readiness", "policy_in_readback"])
def test_approval_is_checked_again_after_slow_startup_io(make_terminal, change):
    api, controller, walt = make_terminal()
    approval = preview(api)
    if change == "grant_in_readiness":
        walt.before_readiness = lambda: setattr(
            walt, "grant", "changed-in-readiness-0123456789abcdef"
        )
    else:

        def replace_policy():
            walt.before_balance = lambda: None
            api._trading_preferences.select_profile(
                "high", api._trading_preferences.get()["revision"]
            )

        walt.before_balance = replace_policy
    result = api.start_autobot(approval["id"])
    assert result["ok"], result
    wait_start(api)
    assert not api._live.snapshot()["automatic"]
    assert not controller.start_calls and not writes(walt)


def test_profile_changes_invalidate_saved_resume_permissions_without_restarting(make_terminal):
    api, controller, walt = make_terminal()
    policy = api._trading_preferences.get()
    api._executor_state.authorize(policy, walt.grant)
    assert api._executor_state.resume_allowed(policy, walt.grant, secure_available=True)
    result = api.save_risk_profile("low", {"risk": {"max_entries_per_day": 8}}, policy["revision"])
    assert result["ok"], result
    assert not api._executor_state.resume_allowed(
        api._trading_preferences.get(), walt.grant, secure_available=True
    )
    assert not api._live.snapshot()["automatic"] and not controller.start_calls
    assert not writes(walt)


def test_resume_flag_cannot_replace_a_valid_durable_authorization(make_terminal):
    api, controller, walt = make_terminal()
    api._live.refresh()
    assert not api._executor_state.raw()["authorization"]
    assert not api.start_autobot(_resume=True)["ok"]
    assert not api._live.snapshot()["automatic"] and not controller.start_calls
    assert not writes(walt)


def test_physical_stop_precedes_a_slow_permission_receipt_write(make_terminal, monkeypatch):
    api, controller, walt = make_terminal()
    api._live._armed = True
    controller._snapshot["running"] = True
    entered, release = threading.Event(), threading.Event()

    def slow_invalidate(*args):
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(api._executor_state, "invalidate", slow_invalidate)
    worker = threading.Thread(target=api.stop_autobot)
    worker.start()
    try:
        assert entered.wait(1)
        assert api._autobot_cancel.is_set()
        assert not api._live.snapshot()["enabled"]
        assert not controller.get_snapshot()["running"]
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive() and not writes(walt)


def test_manual_entry_revalidates_a_lowered_policy_after_its_last_price_read(make_terminal):
    api, controller, walt = make_terminal()
    assert api.select_risk_profile("medium", 0)["ok"]
    assert api.exchange_enable()["ok"]
    result = api.exchange_preview(
        {
            "mode": "walt",
            "action": "open",
            "symbol": "ETH",
            "side": "long",
            "stop": "98",
            "target": "106",
        }
    )
    assert result["ok"], result
    original = walt.call

    def change_after_validation(name, arguments=None):
        answer = original(name, arguments)
        if name == "perps_latest_rate":
            walt.call = original
            api._trading_preferences.select_profile(
                "low", api._trading_preferences.get()["revision"]
            )
        return answer

    walt.call = change_after_validation
    confirmed = api.exchange_confirm(result["preview"]["id"])
    assert not confirmed["ok"]
    assert not writes(walt)


def test_strategy_parameter_drift_cannot_reuse_an_existing_manual_permission(make_terminal):
    api, controller, walt = make_terminal()
    assert api.select_risk_profile("medium", 0)["ok"]
    assert api.exchange_enable()["ok"]
    cfg = controller._config("pro", apply_strategy_parameters=False)
    controller.strategy_preferences.save(cfg.strategy.mode, {"lookback": 35}, cfg.strategy, 0)
    before = len(walt.calls)
    result = api.exchange_preview(
        {
            "mode": "walt",
            "action": "open",
            "symbol": "ETH",
            "side": "long",
            "stop": "98",
            "target": "106",
        }
    )
    assert not result["ok"] and len(walt.calls) == before
    assert not writes(walt)


def test_resume_scheduler_without_a_signed_receipt_never_touches_the_venue(make_terminal):
    api, controller, walt = make_terminal()
    before = api._executor_state.raw()
    api._schedule_resume()
    api._schedule_resume()
    assert api._resume_attempted
    assert api._executor_state.raw() == before
    assert not walt.calls and not walt.interactive_connect_calls
    assert not controller.start_calls and not api._live.snapshot()["automatic"]


def test_resume_scheduler_reconciles_then_starts_only_the_previously_approved_policy(make_terminal):
    api, controller, walt = make_terminal()
    policy = api._approval_policy()
    api._executor_state.authorize(policy, walt.grant)
    api._live._record(
        "prior-submission",
        "uncertain",
        {"kind": "open", "symbol": "ETH", "contract_id": 0, "order_id": "order-1"},
    )
    api._live._uncertain = True
    calls = []
    real_start = api.start_autobot

    def observed_start(*args, **kwargs):
        calls.append((args, kwargs, api._live.recovery_snapshot()))
        return real_start(*args, **kwargs)

    api.start_autobot = observed_start
    api._schedule_resume()
    wait_until(lambda: bool(controller.start_calls) or api._autobot_state["status"] == "error")
    wait_start(api)
    assert controller.start_calls == ["pro"] and api._live.snapshot()["automatic"]
    assert len(calls) == 1 and calls[0][:2] == ((), {"_resume": True})
    assert calls[0][2]["remaining"] == 0
    assert any(name == "perps_get_order" for name, _ in walt.calls)
    assert not walt.interactive_connect_calls and not writes(walt)
    api._schedule_resume()
    assert len(calls) == 1 and controller.start_calls == ["pro"]


def test_resume_with_missing_trading_scope_never_falls_back_to_interactive_authorization(
    make_terminal,
):
    api, controller, walt = make_terminal()
    api._executor_state.authorize(api._approval_policy(), walt.grant)
    walt.trade = False
    api._schedule_resume()
    wait_until(lambda: api._autobot_state["status"] == "error")
    wait_start(api)
    assert not controller.start_calls and not api._live.snapshot()["automatic"]
    assert not walt.interactive_connect_calls and not writes(walt)


@pytest.mark.parametrize(
    "change", ["grant", "unknown_grant", "profile", "parameters", "insecure", "tampered_receipt"]
)
def test_resume_scheduler_rejects_changed_or_unverifiable_authorization_before_venue_reads(
    make_terminal, change
):
    api, controller, walt = make_terminal()
    api._executor_state.authorize(api._approval_policy(), walt.grant)
    if change == "grant":
        walt.grant = "different-offline-verified-grant-01234567"
    elif change == "unknown_grant":
        walt.grant = None
    elif change == "profile":
        api._trading_preferences.select_profile("high", api._trading_preferences.get()["revision"])
    elif change == "parameters":
        cfg = controller._config("pro", apply_strategy_parameters=False)
        controller.strategy_preferences.save(cfg.strategy.mode, {"lookback": 35}, cfg.strategy, 0)
    elif change == "insecure":
        walt.secure = False
    else:
        receipt = json.loads(api._executor_state.path.read_text(encoding="utf-8"))
        receipt["authorization"]["signature"] = "0" * 64
        api._executor_state.path.write_text(json.dumps(receipt), encoding="utf-8")
    attempts = []
    api.start_autobot = lambda *args, **kwargs: attempts.append((args, kwargs)) or {"ok": False}
    api._schedule_resume()
    wait_until(lambda: api._autobot_state["status"] != "restoring")
    assert not attempts and not controller.start_calls
    assert not walt.calls and not walt.interactive_connect_calls
    assert not api._live.snapshot()["automatic"]


@pytest.mark.parametrize("blocker", ["uncertain", "pending"])
def test_resume_scheduler_never_replays_unknown_operations_or_old_confirmation_tokens(
    make_terminal, blocker
):
    api, controller, walt = make_terminal()
    api._executor_state.authorize(api._approval_policy(), walt.grant)
    if blocker == "uncertain":
        api._live._record(
            "unidentified-submission",
            "uncertain",
            {"kind": "open", "symbol": "ETH", "contract_id": 0},
        )
        api._live._uncertain = True
    else:
        assert api.exchange_enable()["ok"]
        put_position(walt)
        prepared = api._live.prepare_close("ETH")
        assert prepared["id"] in api._live._pending
        walt.calls.clear()
    attempts = []
    api.start_autobot = lambda *args, **kwargs: attempts.append((args, kwargs)) or {"ok": False}
    api._schedule_resume()
    wait_until(lambda: api._autobot_state["status"] == "stopped")
    assert not attempts and not controller.start_calls and not writes(walt)
    assert not any(name.startswith("perps_prepare_") for name, _ in walt.calls)
    assert not api._live.snapshot()["automatic"] and not walt.interactive_connect_calls
    if blocker == "uncertain":
        assert api._live.recovery_snapshot()["remaining"] == 1
    else:
        assert prepared["id"] in api._live._pending


def test_executor_transfer_refuses_a_submitted_operation_without_a_terminal_outcome(make_terminal):
    api, controller, walt = make_terminal()
    api._live._record(
        "still-processing",
        "submitted",
        {"kind": "open", "symbol": "ETH", "contract_id": 0, "order_id": "order-1"},
    )
    original = walt.call

    def processing(name, arguments=None):
        if name == "perps_get_order":
            walt.calls.append((name, copy.deepcopy(arguments)))
            return {"order": {"id": "order-1", "status": "processing"}}
        return original(name, arguments)

    walt.call = processing
    result = api.prepare_executor_transfer()
    assert not result["ok"], "an accepted but unresolved order must block executor retirement"
    assert api._executor_state.raw()["role"] == "executor"
    assert api._live.recovery_snapshot()["remaining"] == 1
    assert not writes(walt) and not controller.start_calls


def test_empty_account_transfer_rechecks_then_retires_only_this_local_executor(make_terminal):
    api, controller, walt = make_terminal()
    api._executor_state.authorize(api._approval_policy(), walt.grant)
    first = api.prepare_executor_transfer()
    assert first["ok"], first
    assert api._executor_state.raw()["role"] == "executor" and walt.connected
    result = api.complete_executor_transfer(first["preview"]["id"])
    assert result["ok"], result
    state = api._executor_state.raw()
    assert state["role"] == "retired" and state["authorization"] is None
    assert not state["auto_resume"] and not walt.connected
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
    assert not api.complete_executor_transfer(first["preview"]["id"])["ok"]
    assert not api.start_autobot(_resume=True)["ok"]
    assert not writes(walt) and not controller.start_calls and not walt.interactive_connect_calls


@pytest.mark.parametrize("new_exposure", ["position", "order"])
def test_executor_transfer_revalidates_external_exposure_before_retiring(
    make_terminal, new_exposure
):
    api, controller, walt = make_terminal()
    prepared = api.prepare_executor_transfer()
    assert prepared["ok"], prepared
    if new_exposure == "position":
        put_position(walt)
    else:
        walt.orders = [{"id": "external-pending", "status": "processing"}]
    assert not api.complete_executor_transfer(prepared["preview"]["id"])["ok"]
    assert api._executor_state.raw()["role"] == "executor" and walt.connected
    assert not writes(walt) and not controller.start_calls


def test_executor_transfer_does_not_rely_on_a_cached_contract_catalog(make_terminal):
    api, controller, walt = make_terminal()
    api._live.refresh()
    assert set(api._live._contracts) == {"ETH"}
    original = walt.call

    def current_catalog(name, arguments=None):
        if name == "perps_list_contracts":
            result = original(name, arguments)
            extra = {**result["contracts"][0], "base_asset": "SOL", "contract_id": 7}
            return {"contracts": [*result["contracts"], extra]}
        if name == "perps_list_orders" and arguments["contractId"] == 7:
            walt.calls.append((name, copy.deepcopy(arguments)))
            return {"orders": [{"id": "new-market-pending", "status": "processing"}]}
        return original(name, arguments)

    walt.call = current_catalog
    assert not api.prepare_executor_transfer()["ok"]
    assert any(name == "perps_list_orders" and args["contractId"] == 7 for name, args in walt.calls)
    assert api._executor_state.raw()["role"] == "executor"
    assert not writes(walt) and not controller.start_calls


@pytest.mark.parametrize("action", ["analysis", "pause", "disconnect", "disable", "stop_bot"])
def test_an_explicit_nontrading_action_revokes_resume_instead_of_rebooting_into_auto(
    make_terminal, action
):
    api, controller, walt = make_terminal()
    policy = api._approval_policy()
    api._executor_state.authorize(policy, walt.grant)
    assert api._executor_state.resume_allowed(policy, walt.grant, secure_available=True)
    api._active_grant = walt.grant
    api._start_approvals["old-preview"] = {"id": "old-preview"}
    api._live._armed = True
    actions = {
        "analysis": api.start_analysis,
        "pause": lambda: api.pause_entries(True),
        "disconnect": api.disconnect_walt,
        "disable": lambda: api.live_action("disable"),
        "stop_bot": api.stop_bot,
    }
    result = actions[action]()
    assert result["ok"], result
    assert api._executor_state.raw()["authorization"] is None
    assert not api._executor_state.resume_allowed(policy, walt.grant, secure_available=True)
    assert not api._start_approvals
    assert api._active_grant == walt.grant
    assert not api._live.snapshot()["automatic"]
    starts = list(controller.start_calls)
    api._schedule_resume()
    assert controller.start_calls == starts
    assert not walt.calls and not writes(walt) and not walt.interactive_connect_calls


def test_a_changed_grant_before_policy_capture_never_briefly_arms_the_automatic_worker(
    make_terminal,
):
    api, controller, walt = make_terminal()
    approval = preview(api)
    calls, arm_calls = [], []
    original_policy, original_arm = api._approval_policy, api._live.enable_automatic

    def change_before_capture():
        calls.append(None)
        if len(calls) == 2:
            walt.grant = "changed-before-policy-capture-0123456789abcdef"
        return original_policy()

    def observed_arm(*args, **kwargs):
        arm_calls.append(api._active_grant)
        return original_arm(*args, **kwargs)

    api._approval_policy = change_before_capture
    api._live.enable_automatic = observed_arm
    assert api.start_autobot(approval["id"])["ok"]
    wait_start(api)
    assert len(calls) >= 2 and not arm_calls
    assert not api._live.snapshot()["automatic"] and not controller.start_calls
    assert not writes(walt)


def test_switching_to_analysis_cannot_drop_a_manual_permissions_account_binding(make_terminal):
    api, controller, walt = make_terminal()
    assert api.select_risk_profile("medium", 0)["ok"]
    assert api.exchange_enable()["ok"]
    assert api.start_analysis()["ok"]
    walt.grant = "different-grant-after-analysis-0123456789abcdef"
    before = len(walt.calls)
    result = api.exchange_preview(
        {
            "mode": "walt",
            "action": "open",
            "symbol": "ETH",
            "side": "long",
            "stop": "98",
            "target": "106",
        }
    )
    assert not result["ok"], "analysis must not remove a still-enabled permission's account binding"
    assert len(walt.calls) == before and not writes(walt)
