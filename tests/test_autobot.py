import threading
import time
from pathlib import Path
from types import SimpleNamespace

from walt_breakout.config import load_config
from walt_breakout.terminal import TerminalApi
from walt_breakout.trading_settings import TradingSettingsStore


class Scanner:
    def __init__(self, folder):
        self.data_dir = folder
        self.state = {"running": False, "profile": "guarded"}
        self.started = []
        self.trading_preferences = TradingSettingsStore(folder / "trading-preferences.json")

    def _config(self, *_):
        return self.trading_preferences.apply(
            load_config(Path(__file__).resolve().parents[1] / "config/paper.toml")
        )

    def get_snapshot(self):
        return dict(self.state)

    def set_entries_paused(self, paused):
        pass

    def set_auto_entries_paused(self, paused):
        self.auto_entries_paused = paused

    def _event(self, event):
        pass

    def start(self, profile, enabled=False):
        self.started.append(profile)
        self.state.update(running=True, profile=profile)

    def stop(self):
        self.state["running"] = False


class Walt:
    def __init__(self):
        self.calls = []
        self.before_balance = lambda: None

    def snapshot(self):
        return {
            "connected": True,
            "status": "connected",
            "trading_scope": True,
            "authorization_binding": "offline-fixture-authorization-0123456789",
        }

    def call(self, name, args=None):
        self.calls.append(name)
        if name == "perps_readiness":
            return {"ok": True, "issues": []}
        if name == "balance_get":
            self.before_balance()
            return {"accounts": [{"currency": "USDT", "balance_available": "2"}]}
        if name == "perps_list_positions":
            return {"positions": []}
        if name == "perps_list_contracts":
            return {"contracts": []}
        raise AssertionError("Unexpected write: " + name)

    def disconnect(self):
        pass


def make_api(tmp_path):
    scanner, walt = Scanner(tmp_path), Walt()
    market = SimpleNamespace(stop=lambda: None, snapshot=lambda: {"catalog": [], "tickers": {}})
    api = TerminalApi(controller=scanner, walt=walt, market=market)
    return api, scanner, walt


def wait_started(api):
    deadline = time.monotonic() + 3
    while api._autobot_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not api._autobot_lock.locked()


def approved_start(api):
    api._live.refresh()
    preview = api.autobot_preview()
    assert preview["ok"], preview
    return api.start_autobot(preview["preview"]["id"])


def test_one_button_arms_policy_and_starts_scanner_without_placing_any_order(tmp_path):
    api, scanner, walt = make_api(tmp_path)
    try:
        assert approved_start(api)["ok"]
        wait_started(api)
        assert scanner.started == ["pro"]
        assert api._live.snapshot()["automatic"]
        assert approved_start(api)["ok"]  # Explicit fresh consent is idempotent while running.
        assert scanner.started == ["pro"]
        assert walt.calls.count("perps_readiness") == 1
        api.stop_autobot()
        assert not api._live.snapshot()["enabled"] and not scanner.state["running"]
    finally:
        api._shutdown()


def test_stop_while_balance_is_loading_cancels_start_and_does_not_restart_scanner(tmp_path):
    api, scanner, walt = make_api(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def delayed_read():
        entered.set()
        assert release.wait(3)

    try:
        api._live.refresh()
        preview = api.autobot_preview()
        assert preview["ok"], preview
        walt.before_balance = delayed_read
        api.start_autobot(preview["preview"]["id"])
        assert entered.wait(2)
        api.stop_autobot()
        release.set()
        wait_started(api)
        assert not scanner.started
        assert not api._live.snapshot()["automatic"]
        assert api._autobot_state["status"] == "stopped"
    finally:
        release.set()
        api._shutdown()
