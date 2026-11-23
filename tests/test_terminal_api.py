import copy
import json
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from walt_breakout.config import load_config
from walt_breakout.desktop_core import DesktopController
from walt_breakout.terminal import TerminalApi

TOKEN = "123456789:" + "x" * 35
ROOT = Path(__file__).resolve().parents[1]


class FakeController:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.settings = {
            "profile": "guarded",
            "telegram_enabled": False,
            "token": TOKEN,
            "remember_token": True,
            "chat_id": "123",
        }
        self.state = {"running": False, "profile": "guarded", "account": {}, "telegram": {}}
        self.events = [{"id": 1, "type": "startup"}, {"id": 2, "type": "feed_up"}]
        self.calls = []

    def load_settings(self):
        return copy.deepcopy(self.settings)

    def get_snapshot(self):
        return copy.deepcopy(self.state)

    def get_events(self, after=0):
        return [copy.deepcopy(e) for e in self.events if e["id"] > after]

    def _config(self, profile):
        cfg = load_config(ROOT / "config/paper.toml")
        return replace(cfg, state_path=self.data_dir / f"{profile}.sqlite3")

    def start(self, profile, telegram_enabled, token, chat_id):
        self.calls.append(("start", profile, telegram_enabled, token, chat_id))
        if profile not in {"guarded", "isolated"}:
            raise ValueError("live profile rejected")
        return True

    def save_settings(self, values):
        self.calls.append(("save", copy.deepcopy(values)))
        if values["profile"] not in {"guarded", "isolated"}:
            raise ValueError("live profile rejected")
        self.settings = copy.deepcopy(values)
        return {**values, "token_dpapi": "secret encrypted data"}

    def test_telegram(self, token, chat_id="", send_test=False):
        self.calls.append(("telegram", token, chat_id, send_test))
        return True

    def detect_telegram_chat(self, token):
        self.calls.append(("find_chat", token))
        return True

    def stop(self):
        self.calls.append(("stop",))

    def set_entries_paused(self, value):
        self.entries_paused = value

    def set_auto_entries_paused(self, value):
        self.auto_entries_paused = value

    def run_demo(self):
        self.calls.append(("demo",))
        return True


class FakeMarket:
    def __init__(self):
        self.calls = []
        self.error = None

    def snapshot(self):
        return {
            "connection_status": "idle",
            "last_update": None,
            "error": "",
            "tickers": {"BTC": {"price": None, "change24h": None}},
        }

    def history(self, symbol, interval, limit):
        self.calls.append((symbol, interval, limit))
        if self.error is not None:
            raise self.error
        return [
            {
                "time": 1767225600,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 12.0,
            }
        ]

    def start(self):
        self.calls.append(("start",))

    def stop(self):
        self.calls.append(("stop",))


@pytest.fixture
def api(tmp_path):
    return TerminalApi(FakeController(tmp_path), FakeMarket())


def make_ledger(path, symbol):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, timestamp_ms INTEGER, payload TEXT)"
        )
        conn.execute(
            "INSERT INTO events VALUES (1,?,?)",
            (1767225600000, json.dumps({"type": "paper_open", "symbol": symbol})),
        )


def test_bootstrap_and_state_never_expose_saved_token(api):
    result = api.bootstrap()
    assert result["settings"]["token_saved"] is True
    assert "token" not in result["settings"]
    assert TOKEN not in json.dumps(result)
    assert TOKEN not in json.dumps(api.get_state())
    assert not api._controller.calls and not api._market.calls
    assert result["capabilities"]["mode"] == "walt"
    assert result["capabilities"]["live_supported"] is True
    assert result["capabilities"]["live_execution"] is False


def test_state_event_cursor_is_respected(api):
    assert [e["id"] for e in api.get_state(after=1)["events"]] == [2]


def test_history_review_handles_link_the_exact_signal_without_starting_research_or_trading(api):
    from walt_breakout.decision_cards import paper_card_id

    signal = {
        "symbol": "BTC",
        "side": "long",
        "interval": "1m",
        "end_ms": 1767225600000,
        "reference": "100",
        "stop": "98",
        "target": "106",
        "level": "99",
        "atr": "1",
        "strategy": "ema_crossover",
        "manual_only": False,
    }
    key = "BTC:1m:1767225600000:long:ema_crossover:auto"
    path = api._controller.data_dir / "guarded.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, timestamp_ms INTEGER, payload TEXT)"
        )
        for index, event in enumerate(
            [
                {"type": "signal", "signal": signal, "signal_key": key},
                {"type": "entry_skipped", "signal": key, "reason": "position_limit"},
            ],
            1,
        ):
            conn.execute(
                "INSERT INTO events VALUES (?,?,?)", (index, signal["end_ms"], json.dumps(event))
            )
    state = api.get_state()
    ident = paper_card_id("guarded", key)
    assert all(row["decision_id"] == ident for row in state["history"])
    card = api.decision_detail(ident)
    assert card["ok"] and card["result"]["status"] == "skipped"
    assert card["result"]["strategy"] == "ema_crossover"
    assert not api._market.calls and not api._controller.calls
    assert state["league"]["status"] in {"idle", "stopped"}


def test_malformed_or_oversized_history_does_not_break_the_main_state_poll(api):
    path = api._controller.data_dir / "guarded.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, timestamp_ms INTEGER, payload TEXT)"
        )
        for index, payload in enumerate(
            ["[]", "{bad json", json.dumps({"type": "signal", "signal": []}), "x" * 131073], 1
        ):
            conn.execute("INSERT INTO events VALUES (?,?,?)", (index, 1767225600000, payload))
    result = api.get_state()
    assert result["bot"]["running"] is False
    assert len(result["history"]) == 1
    assert "decision_id" not in result["history"][0]
    assert not api._market.calls and not api._controller.calls


def test_readonly_telegram_actions_never_request_test_message(api):
    assert api.telegram_check()["ok"]
    assert api.telegram_find_chat()["ok"]
    assert api._controller.calls == [("telegram", TOKEN, "", False), ("find_chat", TOKEN)]
    assert api.telegram_send_test(chat_id="123")["ok"]
    assert api._controller.calls[-1] == ("telegram", TOKEN, "123", True)


def test_startup_only_checks_token_without_sending(api):
    api._start_market()
    assert api._market.calls == [("start",)]
    assert api._controller.calls == [("telegram", TOKEN, "123", False)]


@pytest.mark.parametrize("incoming", ["", "   ", None])
def test_empty_token_input_preserves_saved_credential(api, incoming):
    result = api.save_settings(
        {
            "profile": "isolated",
            "telegram_enabled": False,
            "token": incoming,
            "chat_id": "123",
            "remember_token": True,
        }
    )
    assert result["ok"]
    assert api._controller.calls[-1][1]["token"] == TOKEN
    assert TOKEN not in json.dumps(result)
    assert "token_dpapi" not in json.dumps(result)
    api.start_bot("isolated", True, "", "123")
    assert api._controller.calls[-1] == ("start", "isolated", True, TOKEN, "123")


def test_new_credential_is_passed_privately_and_not_returned(api):
    replacement = "987654321:" + "y" * 35
    result = api.save_settings(
        {
            "profile": "guarded",
            "token": replacement,
            "chat_id": "123",
            "remember_token": True,
            "telegram_enabled": False,
        }
    )
    assert result["ok"] and api._controller.settings["token"] == replacement
    assert replacement not in json.dumps(result)


def test_session_only_credential_survives_save_and_blank_ui_input(api, monkeypatch):
    replacement = "987654321:" + "z" * 35

    def save(values):
        api._controller.settings = {**values, "token": "", "remember_token": False}
        return {**api._controller.settings}

    monkeypatch.setattr(api._controller, "save_settings", save)
    result = api.save_settings(
        {"profile": "isolated", "token": replacement, "remember_token": False, "chat_id": "123"}
    )
    assert result["ok"] and not result["token_persisted"]
    api.telegram_check("", "123")
    assert api._controller.calls[-1] == ("telegram", replacement, "123", False)
    assert replacement not in json.dumps(api.bootstrap())
    api._shutdown()
    assert api._session_token == ""


def test_live_profile_rejected_for_start_and_save(api):
    assert not api.start_bot("live")["ok"]
    assert not api.save_settings({"profile": "live", "token": ""})["ok"]
    assert api._controller.settings["profile"] == "guarded"


@pytest.mark.parametrize(
    "method,args",
    [
        ("start_bot", ("guarded", True, "", "123")),
        ("save_settings", ({"profile": "guarded", "token": ""},)),
        ("telegram_check", ()),
        ("telegram_find_chat", ()),
        ("telegram_send_test", ("", "123")),
    ],
)
def test_credential_errors_do_not_echo_raw_tokens(api, monkeypatch, method, args):
    def fail(*args, **kwargs):
        raise OSError("https://api.telegram.org/bot" + TOKEN + "/secret")

    underlying = {
        "start_bot": "start",
        "save_settings": "save_settings",
        "telegram_check": "test_telegram",
        "telegram_find_chat": "detect_telegram_chat",
        "telegram_send_test": "test_telegram",
    }[method]
    monkeypatch.setattr(api._controller, underlying, fail)
    result = getattr(api, method)(*args)
    assert not result["ok"]
    assert TOKEN not in json.dumps(result) and "https://" not in json.dumps(result)


def test_history_success_has_real_source_and_seconds(api):
    result = api.get_history("BTC", "15m", 200)
    assert result["ok"] and result["source"] == "Hyperliquid"
    assert result["data"][0]["time"] == 1767225600
    assert api._market.calls == [("BTC", "15m", 200)]


def test_history_failure_returns_clear_error_without_fake_records(api):
    api._market.error = RuntimeError("bad URL " + TOKEN)
    result = api.get_history("SOL", "5m")
    assert not result["ok"]
    assert "data" not in result and result["error"]
    assert TOKEN not in json.dumps(result)


def test_real_controller_ledger_filename_matches_terminal(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    controller = DesktopController(tmp_path)
    ledger = controller._config("guarded").state_path
    make_ledger(ledger, "BTC")
    api = TerminalApi(controller, FakeMarket())
    assert api.get_state()["history"][0]["symbol"] == "BTC"


def test_switching_profile_never_returns_other_account_history(api):
    make_ledger(api._controller._config("guarded").state_path, "BTC")
    make_ledger(api._controller._config("isolated").state_path, "SOL")
    assert api.get_state()["history"][0]["symbol"] == "BTC"
    api._controller.state["profile"] = "isolated"
    assert api.get_state()["history"][0]["symbol"] == "SOL"


def test_shutdown_is_idempotent_and_does_not_execute_orders(api):
    api._shutdown()
    api._shutdown()
    assert api._controller.calls == [("stop",)]
    assert api._market.calls == [("stop",)]


WALLET_KEY = "wallet-key-for-tests-only-0123456789"
WALLET_SECRET = "wallet-secret-for-tests-only-9876543210"


def wallet_values(**overrides):
    return {
        "provider": "walt",
        "base_url": "https://api.example.com/wallet",
        "docs_url": "https://docs.example.com/wallet",
        "api_key": WALLET_KEY,
        "api_secret": WALLET_SECRET,
        "remember_secrets": False,
        **overrides,
    }


def test_wallet_bootstrap_defaults_are_public_and_execution_remains_blocked(api):
    wallet = api.bootstrap()["wallet"]
    assert not wallet["api_key_saved"] and not wallet["api_secret_saved"]
    assert "api_key" not in wallet and "api_secret" not in wallet
    assert "credentials_dpapi" not in wallet
    assert not wallet["api_verified"] and not wallet["execution_enabled"]
    assert wallet["mode"] == "paper" and wallet["state"] == "integration_blocked"
    assert not api._controller.calls and not api._market.calls


@pytest.mark.parametrize(
    "values",
    [
        None,
        [],
        {"mode": "live", "api_key": WALLET_KEY},
        {"execution_enabled": True, "api_secret": WALLET_SECRET},
        {"base_url": "https://" + WALLET_KEY + "@api.example.com", "api_key": WALLET_KEY},
        {"base_url": "https://127.0.0.1", "api_secret": WALLET_SECRET},
    ],
)
def test_wallet_invalid_save_returns_generic_error_without_exposing_credentials(api, values):
    result = api.save_wallet_settings(values)
    assert result["ok"] is False
    serialized = json.dumps(result)
    assert WALLET_KEY not in serialized and WALLET_SECRET not in serialized
    assert not api._wallet.path.exists()
    assert not api.wallet_settings()["execution_enabled"]


@pytest.mark.parametrize("method", ["save_wallet_settings", "validate_wallet_settings"])
def test_wallet_underlying_errors_never_echo_credentials_or_urls(api, monkeypatch, method):
    def fail(*args, **kwargs):
        raise OSError("https://api.example.com/" + WALLET_KEY + "/" + WALLET_SECRET)

    target = "save_settings" if method == "save_wallet_settings" else "validate_settings"
    monkeypatch.setattr(api._wallet, target, fail)
    result = getattr(api, method)(wallet_values())
    assert result["ok"] is False
    serialized = json.dumps(result)
    assert WALLET_KEY not in serialized and WALLET_SECRET not in serialized
    assert "https://" not in serialized


def test_wallet_session_save_bootstrap_never_returns_or_writes_plaintext(api, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: False)
    result = api.save_wallet_settings(wallet_values(remember_secrets=True))
    assert result["ok"]
    assert result["settings"]["api_key_saved"] and result["settings"]["api_secret_saved"]
    assert result["settings"]["secret_storage"] == "session"
    assert not result["settings"]["remember_secrets"]
    for response in (result, api.bootstrap(), api.wallet_settings(), api.get_state()):
        serialized = json.dumps(response)
        assert WALLET_KEY not in serialized and WALLET_SECRET not in serialized
        assert "credentials_dpapi" not in serialized
    disk = api._wallet.path.read_text(encoding="utf-8")
    assert WALLET_KEY not in disk and WALLET_SECRET not in disk
    assert not api._controller.calls and not api._market.calls


def test_wallet_validation_uses_no_network_and_does_not_save_or_retain_key(api, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Wallet format validation must not make a network request")

    monkeypatch.setattr("socket.socket", forbidden)
    result = api.validate_wallet_settings(wallet_values())
    assert result["ok"] and result["settings"]["local_validated"]
    assert not result["settings"]["api_verified"]
    assert not result["settings"]["execution_enabled"]
    assert not api._wallet.path.exists()
    assert not api.bootstrap()["wallet"]["api_key_saved"]
    assert WALLET_KEY not in json.dumps(result) and WALLET_SECRET not in json.dumps(result)


@pytest.mark.parametrize("book", ["murphy", "grimes", "chan"])
def test_reference_opens_only_fixed_publisher_url(api, monkeypatch, book):
    from walt_breakout.terminal import REFERENCES

    opened = []
    monkeypatch.setattr("walt_breakout.terminal.webbrowser.open", opened.append)
    assert api.open_reference(book)["ok"]
    assert opened == [REFERENCES[book]]
    assert opened[0].startswith("https://")


@pytest.mark.parametrize("book", ["https://evil.example/", "javascript:alert(1)", "", None, [], {}])
def test_reference_rejects_arbitrary_url_or_identifier_without_opening(api, monkeypatch, book):
    opened = []
    monkeypatch.setattr("walt_breakout.terminal.webbrowser.open", opened.append)
    assert api.open_reference(book)["ok"] is False
    assert not opened


def test_shutdown_clears_session_wallet_credentials_exactly_once(api, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: False)
    assert api.save_wallet_settings(wallet_values())["ok"]
    clear = api._wallet.clear_session
    cleared = []

    def record_clear():
        cleared.append(True)
        clear()

    monkeypatch.setattr(api._wallet, "clear_session", record_clear)
    api._shutdown()
    api._shutdown()
    assert cleared == [True]
    assert not api.wallet_settings()["api_key_saved"]
    assert not api.wallet_settings()["api_secret_saved"]
    assert not api.wallet_settings()["configured"]
    assert api._controller.calls == [("stop",)]
    assert api._market.calls == [("stop",)]
