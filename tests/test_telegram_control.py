import copy
import json
import time

import pytest

from walt_breakout.telegram_control import TelegramControl


class Api:
    def __init__(self):
        self.calls = []

    def get_state(self, *args):
        return {
            "bot": {"status": "Работает", "health": {}, "account": {}, "profile": "pro"},
            "live": {"account": {"positions": []}, "connection": {}, "pending": []},
            "market": {"catalog": [], "tickers": {}},
            "trading_settings": {
                "revision": 0,
                "authorization_binding": "test-grant",
                "profile_id": "low",
                "risk": {"capital_limit": "5", "per_trade_pct": ".005", "total_risk_pct": ".01"},
            },
        }

    def autobot_preview(self):
        self.calls.append("preview")
        return {
            "ok": True,
            "preview": {
                "id": "owner-preview",
                "expires_ms": int(time.time() * 1000) + 120000,
                "policy_revision": 0,
                "account_binding": "test-grant",
                "policy": self.get_state()["trading_settings"],
            },
        }

    def start_autobot(self, preview_id):
        assert preview_id == "owner-preview"
        self.calls.append("run")
        return {"ok": True, "message": "start"}

    def stop_autobot(self):
        self.calls.append("stop")
        return {"ok": True, "message": "stop"}

    def pause_entries(self, *args):
        self.calls.append("pause")
        return {"ok": True, "message": "paused"}

    def save_trading_settings(self, maximum):
        self.calls.append(("slots", maximum))
        return {"ok": True, "message": "Лимит сохранён"}


@pytest.fixture
def remote(tmp_path):
    api = Api()
    control = TelegramControl(api, tmp_path)
    control._owner = 123
    control._token = "secret-not-printed"
    sent = []
    control._request = (
        lambda method, payload, **kwargs: sent.append((method, copy.deepcopy(payload))) or {}
    )
    return control, api, sent


def message(text, actor=123, chat=123, kind="private", date=None):
    return {
        "update_id": 4,
        "message": {
            "date": int(time.time()) if date is None else date,
            "chat": {"id": chat, "type": kind},
            "from": {"id": actor, "is_bot": False},
            "text": text,
        },
    }


@pytest.mark.parametrize(
    "update",
    [
        message("/run", actor=999),
        message("/run", chat=999),
        message("/run", kind="group"),
        message("/run", date=0),
        {"edited_message": message("/run")["message"]},
    ],
)
def test_only_fresh_owner_private_commands_can_control(remote, update):
    control, api, sent = remote
    assert control.handle_update(update) is False
    assert not api.calls and not sent


def test_start_opens_menu_not_live_trading(remote):
    control, api, sent = remote
    assert control.handle_update(message("/start"))
    assert not api.calls
    payload = sent[-1][1]
    assert payload["chat_id"] == 123 and payload["reply_markup"]["inline_keyboard"]
    assert "реальные сделки" in payload["text"]
    assert control._token not in json.dumps(payload)


def test_status_card_is_html_and_escapes_backend_values(remote):
    control, api, sent = remote
    original = api.get_state
    state = original()
    state["live"]["message"] = "<script>alert(1)</script>"
    api.get_state = lambda *args, **kwargs: copy.deepcopy(state)
    assert control.handle_update(message("/status"))
    payload = sent[-1][1]
    assert payload["parse_mode"] == "HTML"
    assert "<b>" in payload["text"]
    assert "&lt;script&gt;" in payload["text"]
    assert "<script>" not in payload["text"]
    assert control._token not in json.dumps(payload)


@pytest.mark.parametrize("preference", [None, False, 0, 1, "true"])
def test_price_alerts_require_explicit_telegram_opt_in(remote, monkeypatch, preference):
    control, api, sent = remote
    monkeypatch.setattr(control, "snapshot", lambda: {"running": True})
    control.notify({"type": "price_alert", "symbol": "BTC", "notify_telegram": preference})
    assert control._notifications.empty()
    assert not api.calls and not sent


def test_opted_in_price_alert_is_queued_without_trading_or_sending_from_the_ui(remote, monkeypatch):
    control, api, sent = remote
    monkeypatch.setattr(control, "snapshot", lambda: {"running": True})
    event = {
        "type": "price_alert",
        "symbol": "BTC",
        "message": "Цена выше порога",
        "notify_telegram": True,
    }
    control.notify(event)
    queued = control._notifications.get_nowait()
    assert queued == event and queued is not event
    assert "Торговая заявка не создаётся" in control._notification_text(queued)
    assert not api.calls and not sent


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("live_signal_skipped", "сигнал пропущен"),
        ("live_exit_queued", "выход"),
    ],
)
def test_live_decisions_are_notified_to_the_owner(remote, monkeypatch, kind, expected):
    control, api, sent = remote
    monkeypatch.setattr(control, "snapshot", lambda: {"running": True})
    control.notify({"type": kind, "symbol": "BTC", "reason": "нет свежего Walt"})
    queued = control._notifications.get_nowait()
    text = control._notification_text(queued)
    assert expected in text and "нет свежего Walt" in text
    assert not api.calls and not sent


def test_disconnected_telegram_does_not_accumulate_price_alerts(remote, monkeypatch):
    control, api, sent = remote
    monkeypatch.setattr(control, "snapshot", lambda: {"running": False})
    control.notify({"type": "price_alert", "symbol": "BTC", "notify_telegram": True})
    assert control._notifications.empty()
    assert not api.calls and not sent


@pytest.mark.parametrize(
    "command,expected", [("/run", "preview"), ("/stop", "stop"), ("/pause", "pause")]
)
def test_explicit_owner_controls_route_once(remote, command, expected):
    control, api, _ = remote
    assert control.handle_update(message(command))
    assert api.calls == [expected]


def test_callback_requires_current_session_and_matching_owner(remote):
    control, api, sent = remote
    callback = {
        "update_id": 5,
        "callback_query": {
            "id": "cb",
            "from": {"id": 123, "is_bot": False},
            "message": {"chat": {"id": 123, "type": "private"}},
            "data": "d:old:run",
        },
    }
    assert not control.handle_update(callback)
    callback["callback_query"]["data"] = control._button("Запуск", "run")["callback_data"]
    assert control.handle_update(callback)
    assert api.calls == ["preview"]
    assert sent[0][0] == "answerCallbackQuery"


def test_remote_settings_contain_no_bot_token(remote):
    control, _, _ = remote
    control._save()
    assert control._token not in control.path.read_text()
    assert control._token not in json.dumps(control.snapshot())


def test_owner_slots_command_routes_through_shared_validation_api(remote):
    control, api, sent = remote
    assert control.handle_update(message("/slots 3"))
    assert api.calls == [("slots", "3")]
    assert "Лимит сохранён" in sent[-1][1]["text"]
    assert not control.handle_update(message("/slots 10", actor=999))
    assert api.calls == [("slots", "3")]


def test_slots_without_argument_shows_help_without_changing_policy(remote):
    control, api, sent = remote
    assert control.handle_update(message("/slots"))
    assert not api.calls and "/slots 3" in sent[-1][1]["text"]
