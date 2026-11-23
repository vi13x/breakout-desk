"""Owner/session-bound exchange UI. No Telegram or trading server is contacted."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from walt_breakout.telegram_control import TelegramControl

LONG_SYMBOL = "HIP3:" + "A" * 56


class Api:
    def __init__(self, clock):
        self.clock, self.calls = clock, []
        self.fail_confirm = False
        self.preview_change = {}
        self.state = {
            "bot": {
                "profile": "pro",
                "status": "Работает",
                "health": {},
                "account": {
                    "cash": "5",
                    "positions": {
                        "SOL": {
                            "side": "long",
                            "entry": "100",
                            "quantity": ".01",
                            "stop": "98",
                            "target": "105",
                        },
                    },
                },
            },
            "live": {
                "enabled": True,
                "automatic": False,
                "connection": {"connected": True, "trading_scope": True},
                "account": {
                    "available": "2",
                    "currency": "USDT",
                    "positions": [
                        {
                            "contract_base_asset": "ETH",
                            "side": "long",
                            "leverage": 1,
                            "value_base": ".01",
                            "avg_entry_price": "100",
                            "margin_quote": "1",
                            "liquidation_price": "1",
                            "funding_paid_quote": "0",
                        }
                    ],
                },
                "pending": [],
                "history": [],
            },
            "market": {
                "catalog": [{"symbol": s} for s in ("BTC", "ETH", "SOL", "HYPE", LONG_SYMBOL)],
                "tickers": {"SOL": {"price": 100}},
            },
            "trading_settings": {
                "revision": 0,
                "authorization_binding": "test-grant",
                "profile_id": "low",
                "risk": {"capital_limit": "5", "per_trade_pct": ".005", "total_risk_pct": ".01"},
            },
        }

    def get_state(self, after=0):
        return copy.deepcopy(self.state)

    def exchange_preview(self, values):
        self.calls.append(("preview", copy.deepcopy(values)))
        return {
            "ok": True,
            "preview": {
                "id": "opaque-preview-handle",
                "mode": values["mode"],
                "kind": values["action"],
                "symbol": values["symbol"],
                "side": values.get("side", "long"),
                "amount": "1.2",
                "quantity": ".012",
                "reference": "100",
                "stop": values.get("stop", "98"),
                "target": values.get("target", "105"),
                "estimated_risk": ".01",
                "risk_budget": ".025",
                "expires_ms": int(self.clock[0] * 1000) + 30_000,
                "warnings": [],
                **self.preview_change,
            },
        }

    def exchange_confirm(self, ident):
        self.calls.append(("confirm", ident))
        if self.fail_confirm:
            raise OSError("ambiguous send")
        return {"ok": True, "message": "Операция принята"}

    def exchange_cancel(self, ident):
        self.calls.append(("cancel", ident))
        return {"ok": True}

    def exchange_enable(self):
        self.calls.append(("enable",))
        self.state["live"]["enabled"] = True
        return {"ok": True}

    def exchange_connect(self):
        self.calls.append(("connect",))
        return {"ok": True, "message": "Завершите авторизацию на компьютере"}

    def start_analysis(self):
        self.calls.append(("analyze",))
        return {"ok": True, "message": "Анализ без автоматических сделок запущен"}

    def autobot_preview(self):
        self.calls.append(("autobot_preview",))
        return {
            "ok": True,
            "preview": {
                "id": "owner-preview",
                "expires_ms": int(self.clock[0] * 1000) + 120000,
                "policy_revision": 0,
                "account_binding": "test-grant",
                "policy": self.get_state()["trading_settings"],
            },
        }

    def start_autobot(self, preview_id):
        self.calls.append(("run", preview_id))
        return {"ok": True, "message": "Запуск Walt"}

    def stop_autobot(self):
        self.calls.append(("stop",))
        return {"ok": True, "message": "Остановлен"}

    def exchange_orders(self, symbol):
        self.calls.append(("orders", symbol))
        return {"ok": True, "orders": [{"id": "1", "side": "long", "status": "filled"}]}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(
        "walt_breakout.telegram_control.time", SimpleNamespace(time=lambda: clock[0])
    )
    api = Api(clock)
    control = TelegramControl(api, tmp_path)
    control._owner, control._token = 123, "private-telegram-token"
    sent = []
    control._request = (
        lambda method, payload, **kwargs: sent.append((method, copy.deepcopy(payload))) or {}
    )
    return SimpleNamespace(control=control, api=api, sent=sent, clock=clock)


def say(desk, value, *, actor=123, age=0):
    return desk.control.handle_update(
        {
            "message": {
                "date": int(desk.clock[0] - age),
                "chat": {"id": actor, "type": "private"},
                "from": {"id": actor, "is_bot": False},
                "text": value,
            }
        }
    )


def callback(desk, data, actor=123):
    return desk.control.handle_update(
        {
            "callback_query": {
                "id": "callback",
                "from": {"id": actor, "is_bot": False},
                "message": {"chat": {"id": actor, "type": "private"}},
                "data": data,
            }
        }
    )


def buttons(desk):
    payload = next(payload for method, payload in reversed(desk.sent) if method == "sendMessage")
    return [b for row in payload["reply_markup"]["inline_keyboard"] for b in row]


def click(desk, label):
    data = next(b["callback_data"] for b in buttons(desk) if b["text"] == label)
    assert callback(desk, data)
    return data


def open_preview(desk, mode="paper", amount="risk", symbol="SOL"):
    say(desk, "/trade")
    click(desk, "Paper · виртуальные средства" if mode == "paper" else "Walt · реальные средства")
    say(desk, symbol)
    click(desk, "Купить / Long")
    if amount == "risk":
        click(desk, "Рассчитать по риску")
    else:
        say(desk, amount)
    say(desk, "98,5")
    say(desk, "105")


def test_clickable_manual_flow_previews_only_then_confirms_once(desk):
    open_preview(desk, amount="1,25")
    assert desk.api.calls == [
        (
            "preview",
            {
                "action": "open",
                "mode": "paper",
                "symbol": "SOL",
                "side": "long",
                "amount": "1.25",
                "stop": "98.5",
                "target": "105",
            },
        )
    ]
    data = click(desk, "Подтвердить Paper")
    assert desk.api.calls[-1] == ("confirm", "opaque-preview-handle")
    assert not callback(desk, data)
    assert len([c for c in desk.api.calls if c[0] == "confirm"]) == 1
    assert desk.control._draft is None


def test_walt_uses_explicit_mode_and_risk_amount(desk):
    open_preview(desk, mode="walt")
    assert desk.api.calls[0][1]["mode"] == "walt" and desk.api.calls[0][1]["amount"] == ""
    assert "реальные средства" in desk.sent[-1][1]["text"]
    click(desk, "Подтвердить в Walt")
    assert desk.api.calls[-1][0] == "confirm"


def test_permission_button_does_not_start_autobot_or_open_trade(desk):
    desk.api.state["live"]["enabled"] = False
    say(desk, "/trade")
    click(desk, "Walt · реальные средства")
    assert desk.control._draft["phase"] == "permission" and not desk.api.calls
    click(desk, "Разрешить ручную торговлю")
    assert desk.api.calls == [("enable",)]
    assert desk.control._draft["phase"] == "symbol"


def test_search_includes_full_catalog_and_callbacks_fit_64_bytes(desk):
    say(desk, "/trade")
    click(desk, "Paper · виртуальные средства")
    say(desk, "HIP3")
    assert any(b["text"] == LONG_SYMBOL for b in buttons(desk))
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons(desk))
    click(desk, LONG_SYMBOL)
    assert desk.control._draft["values"]["symbol"] == LONG_SYMBOL


@pytest.mark.parametrize("value", ["0", "-2", "NaN", "Infinity", "1e200", "0.5%", "abc"])
def test_invalid_numeric_input_cannot_advance_or_preview(desk, value):
    say(desk, "/trade")
    click(desk, "Paper · виртуальные средства")
    say(desk, "SOL")
    click(desk, "Купить / Long")
    say(desk, value)
    assert desk.control._draft["phase"] == "amount" and not desk.api.calls


@pytest.mark.parametrize("command", ["/cancel", "/menu", "/status", "/stop", "/trade"])
def test_navigation_or_command_cancels_existing_preview(desk, command):
    open_preview(desk)
    say(desk, command)
    assert ("cancel", "opaque-preview-handle") in desk.api.calls
    assert not any(c[0] == "confirm" for c in desk.api.calls)


@pytest.mark.parametrize("seconds", [31, 301])
def test_expired_preview_and_expired_draft_never_execute(desk, seconds):
    open_preview(desk)
    data = next(b["callback_data"] for b in buttons(desk) if b["text"] == "Подтвердить Paper")
    desk.clock[0] += seconds
    callback(desk, data)
    assert not any(c[0] == "confirm" for c in desk.api.calls)
    if seconds > 120:
        say(desk, "/menu")  # Expired callbacks are rejected before draft dispatch.
    assert ("cancel", "opaque-preview-handle") in desk.api.calls


def test_ambiguous_confirm_is_consumed_without_retry(desk):
    open_preview(desk)
    desk.api.fail_confirm = True
    data = click(desk, "Подтвердить Paper")
    callback(desk, data)
    assert len([c for c in desk.api.calls if c[0] == "confirm"]) == 1
    assert desk.control._draft is None


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "walt"},
        {"kind": "close"},
        {"symbol": "BTC"},
        {"side": "short"},
    ],
)
def test_mismatched_preview_is_cancelled_and_not_confirmable(desk, change):
    desk.api.preview_change = change
    open_preview(desk)
    assert desk.control._draft["phase"] == "retry"
    assert desk.api.calls[-1] == ("cancel", "opaque-preview-handle")
    assert not any(b["text"].startswith("Подтвердить") for b in buttons(desk))


def test_old_draft_buttons_cannot_change_new_draft(desk):
    say(desk, "/trade")
    old = next(b["callback_data"] for b in buttons(desk) if b["text"].startswith("Paper"))
    say(desk, "/trade")
    ident = desk.control._draft["id"]
    callback(desk, old)
    assert desk.control._draft["id"] == ident and desk.control._draft["phase"] == "mode"
    assert not desk.api.calls


def test_old_step_button_cannot_advance_twice(desk):
    say(desk, "/trade")
    click(desk, "Paper · виртуальные средства")
    say(desk, "SOL")
    old = click(desk, "Купить / Long")
    callback(desk, old)
    assert desk.control._draft["phase"] == "amount" and not desk.api.calls


def test_foreign_and_stale_inputs_do_not_touch_owner_draft(desk):
    say(desk, "/trade")
    before = copy.deepcopy(desk.control._draft)
    data = next(b["callback_data"] for b in buttons(desk) if b["text"].startswith("Paper"))
    assert not callback(desk, data, actor=999)
    assert not say(desk, "Paper", actor=999)
    assert not say(desk, "Paper", age=121)
    assert not callback(desk, data.replace(desk.control._session, "oldsession"))
    assert desk.control._draft == before and not desk.api.calls


@pytest.mark.parametrize("mode,symbol", [("walt", "ETH"), ("paper", "SOL")])
def test_positions_close_and_protect_use_exchange_preview(desk, mode, symbol):
    say(desk, "/positions" if mode == "walt" else "/paper_positions")
    click(desk, "Закрыть" if mode == "walt" else "Закрыть Paper")
    assert desk.api.calls[-1] == ("preview", {"action": "close", "mode": mode, "symbol": symbol})
    assert not any(c[0] == "confirm" for c in desk.api.calls)
    say(desk, "/positions" if mode == "walt" else "/paper_positions")
    click(desk, "Изменить SL/TP")
    say(desk, "99")
    say(desk, "106")
    assert desk.api.calls[-1] == (
        "preview",
        {
            "action": "protect",
            "mode": mode,
            "symbol": symbol,
            "stop": "99",
            "target": "106",
        },
    )


def test_analyze_and_funding_are_explicit_and_never_open_trade(desk):
    say(desk, "/menu")
    click(desk, "Автобот")
    click(desk, "Анализ без сделок")
    assert desk.api.calls == [("analyze",)]
    say(desk, "/account")
    funding = next(b for b in buttons(desk) if b["text"] == "Пополнить в Walt")
    assert funding == {"text": "Пополнить в Walt", "url": "https://t.me/walt"}
    assert "отдельный счёт агента" in desk.sent[-1][1]["text"]
    assert desk.api.calls == [("analyze",)]


def test_no_secret_or_emoji_is_exposed(desk):
    desk.api.preview_change = {"warnings": [{"confirmationToken": "server-secret"}]}
    open_preview(desk)
    rendered = json.dumps(desk.sent, ensure_ascii=False)
    assert "server-secret" not in rendered and desk.control._token not in rendered
    source = Path(__file__).parents[1] / "src/walt_breakout/telegram_control.py"
    assert not any(ord(char) >= 0x1F000 for char in source.read_text(encoding="utf-8"))


def test_trade_draft_is_memory_only_and_notifications_include_paper(desk):
    open_preview(desk)
    desk.control._save()
    saved = desk.control.path.read_text()
    assert "opaque-preview-handle" not in saved and "draft" not in saved
    desk.control._state["running"] = True
    for kind in ("paper_open", "paper_close", "live_submitted", "risk_halt"):
        desk.control.notify({"type": kind, "symbol": "SOL"})
    assert desk.control._notifications.qsize() == 4


def test_paper_close_notification_uses_net_result_after_costs():
    text = TelegramControl._notification_text(
        {
            "type": "paper_close",
            "symbol": "SOL",
            "side": "long",
            "quantity": ".01",
            "entry": "100",
            "exit": "102",
            "net_pnl": ".017",
            "pnl": ".02",
        }
    )
    assert "Чистый результат: .017" in text and "Выход: 102" in text
    assert "Чистый результат: .02" not in text


def test_paper_open_notification_shows_protection_without_unrealized_result():
    text = TelegramControl._notification_text(
        {
            "type": "paper_open",
            "symbol": "SOL",
            "side": "short",
            "quantity": ".01",
            "entry": "100",
            "stop": "102",
            "target": "95",
        }
    )
    assert "SHORT" in text and "SL: 102 · TP: 95" in text
    assert "результат" not in text.lower()
