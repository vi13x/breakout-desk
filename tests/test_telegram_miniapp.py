"""Mini App links configure only an inert local verifier; no real Telegram calls."""

import copy
import json

import pytest
from test_telegram_control import Api, message

import walt_breakout.telegram_control as module
from walt_breakout.telegram_control import TelegramControl, public_miniapp_url

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk-12345"
URL = "https://mini.example/mini/"


@pytest.fixture
def panel(tmp_path, monkeypatch):
    control, configured, sent, started = TelegramControl(Api(), tmp_path), [], [], []
    monkeypatch.setattr(
        module,
        "configure_go_telegram",
        lambda token, owner, *, enabled=True: configured.append((token, owner, enabled))
        or (URL if enabled else None),
    )

    class InertThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            started.append(self.kwargs["target"])

        def is_alive(self):
            return False

    monkeypatch.setattr(module.threading, "Thread", InertThread)

    def request(method, payload, **kwargs):
        sent.append((method, copy.deepcopy(payload)))
        return {"username": "inert_test_bot"} if method == "getMe" else {}

    control._request = request
    return control, configured, sent, started


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "http://mini.example/mini/",
        "http://127.0.0.1:8765/mini/",
        "https://localhost/mini/",
        "https://127.0.0.1/mini/",
        "https://192.168.0.1/mini/",
        "https://user:secret@mini.example/mini/",
        "https://mini.example/mini/?token=secret",
        "https://mini.example/mini/#bearer",
        "https://mini.example:99999/mini/",
        "https://mini.example/\nmini/",
        "https://mini.example\\evil/",
    ],
)
def test_miniapp_buttons_never_use_plaintext_local_or_secret_bearing_urls(url):
    assert public_miniapp_url(url) is None


def test_enable_configures_go_before_starting_the_existing_single_poller_and_persists_no_token(
    panel,
):
    control, configured, sent, started = panel
    state = control.enable(TOKEN, "123")
    assert configured == [(TOKEN, 123, True)]
    assert started == [control._run] and sent == []
    assert state["enabled"] and state["miniapp_available"]
    assert TOKEN not in control.path.read_text() and TOKEN not in json.dumps(state)
    assert control._menu()["inline_keyboard"][-1] == [
        {"text": "Открыть терминал", "web_app": {"url": URL}}
    ]


@pytest.mark.parametrize("method", ["disable", "shutdown"])
def test_disable_and_shutdown_revoke_local_go_sessions_and_remove_the_button(panel, method):
    control, configured, _, _ = panel
    control.enable(TOKEN, 123)
    getattr(control, method)()
    assert configured[-1] == ("", 0, False)
    assert not control.snapshot()["miniapp_available"]
    assert not any(
        "web_app" in button for row in control._menu()["inline_keyboard"] for button in row
    )


def test_no_public_https_configuration_preserves_legacy_commands_and_has_no_webapp(
    panel, monkeypatch
):
    control, configured, sent, started = panel
    monkeypatch.setattr(module, "configure_go_telegram", lambda *args, **kwargs: None)
    state = control.enable(TOKEN, 123)
    assert state["enabled"] and not state["miniapp_available"] and len(started) == 1
    assert control.handle_update(message("/app"))
    assert "HTTPS" in sent[-1][1]["text"] and "Локальный адрес" in sent[-1][1]["text"]
    assert control.api.calls == [] and configured == []
    assert not any(
        "web_app" in button
        for row in sent[-1][1]["reply_markup"]["inline_keyboard"]
        for button in row
    )


def test_app_command_remains_private_owner_only_and_never_starts_trading(panel):
    control, _, sent, _ = panel
    control.enable(TOKEN, 123)
    assert not control.handle_update(message("/app", actor=999))
    assert sent == []
    assert control.handle_update(message("/app"))
    assert control.api.calls == []
    payload = sent[-1][1]
    assert (
        payload["chat_id"] == 123
        and payload["reply_markup"]["inline_keyboard"][-1][0]["web_app"]["url"] == URL
    )


@pytest.mark.parametrize("configured_url", [URL, None])
def test_runtime_sets_chat_menu_only_for_the_owner_and_only_with_public_https(
    panel, monkeypatch, configured_url
):
    control, _, sent, _ = panel
    control._token, control._owner, control._miniapp_url = TOKEN, 123, configured_url
    monkeypatch.setattr(control, "_start_dispatcher", lambda: False)
    control._run()
    menus = [payload for method, payload in sent if method == "setChatMenuButton"]
    assert menus == (
        [
            {
                "chat_id": 123,
                "menu_button": {"type": "web_app", "text": "Терминал", "web_app": {"url": URL}},
            }
        ]
        if configured_url
        else []
    )
    commands = next(payload["commands"] for method, payload in sent if method == "setMyCommands")
    assert {"app", "menu", "trade", "run", "stop", "risk", "slots"} <= {
        row["command"] for row in commands
    }
    assert control.api.calls == []


def test_rejected_bot_menu_does_not_disable_the_existing_text_control(panel, monkeypatch):
    control, configured, sent, _ = panel
    control._token, control._owner, control._miniapp_url = TOKEN, 123, URL
    original = control._request

    def rejected_menu(method, payload, **kwargs):
        if method == "setChatMenuButton":
            raise RuntimeError("private-rejection-detail")
        return original(method, payload, **kwargs)

    control._request = rejected_menu
    monkeypatch.setattr(control, "_start_dispatcher", lambda: False)
    control._run()
    assert any(method == "sendMessage" for method, _ in sent)
    assert configured[-1] == ("", 0, False)
    assert "private-rejection-detail" not in json.dumps(control.snapshot())


def test_failed_go_configuration_cannot_start_a_poller_or_persist_credentials(panel, monkeypatch):
    control, _, sent, started = panel

    def unavailable(*args, **kwargs):
        raise OSError("private-go-error")

    monkeypatch.setattr(module, "configure_go_telegram", unavailable)
    with pytest.raises(OSError):
        control.enable(TOKEN, 123)
    assert not started and not sent and control._token == ""
    assert not control.snapshot()["enabled"] and not control.path.exists()
    control._miniapp_url = URL
    control.shutdown()
    assert control._miniapp_url is None
    assert "private-go-error" not in json.dumps(control.snapshot())


def test_rendering_the_menu_only_uses_the_cached_url_and_makes_no_configuration_call(
    panel, monkeypatch
):
    control, _, sent, _ = panel
    control._miniapp_url = URL

    def unexpected(*args, **kwargs):
        raise AssertionError("rendering may not configure a server")

    monkeypatch.setattr(module, "configure_go_telegram", unexpected)
    assert control._menu()["inline_keyboard"][-1][0]["web_app"]["url"] == URL
    assert not sent and not control.api.calls
