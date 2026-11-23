"""Expiring policy/grant-bound owner capabilities with an inert Terminal API."""

import copy
from types import SimpleNamespace

import pytest
from test_telegram_exchange import Api, buttons, callback, click, say

from walt_breakout.telegram_control import TelegramControl


class PolicyApi(Api):
    def __init__(self, clock):
        super().__init__(clock)
        self.fail_start = False
        self.risks = {}
        for identifier, risk in (("low", ".001"), ("medium", ".005"), ("high", ".02")):
            self.risks[identifier] = {
                "capital_limit": "5",
                "per_trade_pct": risk,
                "total_risk_pct": ".05",
                "daily_loss_pct": ".05",
                "max_drawdown_pct": ".10",
                "reserve_quote": ".5",
                "max_positions": 2,
            }
        self.state["trading_settings"].update(
            risk=copy.deepcopy(self.risks["low"]),
            strategy_mode="breakout",
            max_positions=2,
        )

    def trading_settings(self):
        return copy.deepcopy(self.state["trading_settings"])

    def autobot_preview(self):
        self.calls.append(("autobot_preview",))
        settings = self.trading_settings()
        return {
            "ok": True,
            "preview": {
                "id": "bound-owner-start",
                "expires_ms": int(self.clock[0] * 1000) + 120_000,
                "policy_revision": settings["revision"],
                "account_binding": settings["authorization_binding"],
                "policy": settings,
                "auto_resume": False,
            },
        }

    def start_autobot(self, preview_id):
        self.calls.append(("run", preview_id))
        if self.fail_start:
            raise OSError("synthetic ambiguous control request")
        return {"ok": True, "message": "Запуск подтверждён"}

    def risk_profiles(self):
        return {
            "ok": True,
            "result": {
                **self.trading_settings(),
                "profiles": [
                    {"id": identifier, "name": identifier, "risk": copy.deepcopy(risk)}
                    for identifier, risk in self.risks.items()
                ],
            },
        }

    def select_risk_profile(self, identifier, revision):
        self.calls.append(("select", identifier, revision))
        settings = self.state["trading_settings"]
        if revision != settings["revision"]:
            return {"ok": False, "message": "Версия изменилась"}
        settings.update(
            profile_id=identifier, revision=revision + 1, risk=copy.deepcopy(self.risks[identifier])
        )
        return {"ok": True, "message": "Профиль выбран"}

    def reset_risk_profile(self, identifier, revision):
        self.calls.append(("reset", identifier, revision))
        settings = self.state["trading_settings"]
        if revision != settings["revision"]:
            return {"ok": False, "message": "Версия изменилась"}
        settings["revision"] += 1
        return {"ok": True, "message": "Профиль сброшен"}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr("walt_breakout.telegram_control.time.time", lambda: clock[0])
    api = PolicyApi(clock)
    control = TelegramControl(api, tmp_path)
    control._owner, control._token = 123, "never-send-a-real-token"
    sent = []
    control._request = (
        lambda method, payload, **kwargs: sent.append((method, copy.deepcopy(payload))) or {}
    )
    return SimpleNamespace(control=control, api=api, sent=sent, clock=clock)


def find(desk, label):
    return next(button["callback_data"] for button in buttons(desk) if button["text"] == label)


def test_run_only_previews_and_registered_confirmation_starts_once(desk):
    say(desk, "/run")
    assert desk.api.calls == [("autobot_preview",)]
    text = desk.sent[-1][1]["text"]
    assert "Низкий" in text and "0.100%" in text and "реальные средства" in text
    data = find(desk, "Подтвердить запуск Walt")
    assert len(data.encode()) <= 64 and "bound-owner-start" not in data
    assert callback(desk, data)
    assert desk.api.calls[-1] == ("run", "bound-owner-start")
    assert not callback(desk, data)
    assert sum(call[0] == "run" for call in desk.api.calls) == 1


@pytest.mark.parametrize("change", ["revision", "risk", "grant"])
def test_launch_callback_cannot_run_after_policy_or_authorization_changes(desk, change):
    say(desk, "/run")
    data = find(desk, "Подтвердить запуск Walt")
    settings = desk.api.state["trading_settings"]
    if change == "revision":
        settings["revision"] += 1
    elif change == "risk":
        settings["risk"]["per_trade_pct"] = ".02"
    else:
        settings["authorization_binding"] = "different-valid-grant"
    assert callback(desk, data)
    assert not any(call[0] == "run" for call in desk.api.calls)
    assert "изменились" in desk.sent[-1][1]["text"]


def test_unknown_grant_does_not_offer_a_start_confirmation(desk):
    desk.api.state["trading_settings"]["authorization_binding"] = None
    say(desk, "/run")
    assert all(button["text"] != "Подтвердить запуск Walt" for button in buttons(desk))
    assert desk.control._run_preview is None
    assert not any(call[0] == "run" for call in desk.api.calls)


def test_high_profile_preview_displays_actual_captured_high_risk(desk):
    settings = desk.api.state["trading_settings"]
    settings.update(profile_id="high", risk=copy.deepcopy(desk.api.risks["high"]))
    say(desk, "/run")
    text = desk.sent[-1][1]["text"]
    assert "Высокий" in text and "Риск входа: 2.00%" in text
    assert "Выделенный капитал: 5" in text and "выключено" in text
    assert not any(call[0] == "run" for call in desk.api.calls)


@pytest.mark.parametrize("seconds", [120, 121, 3600])
def test_all_old_callback_capabilities_expire_even_in_the_same_session(desk, seconds):
    say(desk, "/run")
    data = find(desk, "Подтвердить запуск Walt")
    desk.clock[0] += seconds
    assert not callback(desk, data)
    assert not any(call[0] == "run" for call in desk.api.calls)


def test_raw_commands_cannot_forge_a_launch_confirmation_and_ambiguous_confirm_is_consumed(desk):
    say(desk, "/run")
    say(desk, "/run-confirm:bound-owner-start")
    assert not any(call[0] == "run" for call in desk.api.calls)
    say(desk, "/run")
    data = find(desk, "Подтвердить запуск Walt")
    desk.api.fail_start = True
    with pytest.raises(OSError):
        callback(desk, data)
    assert not callback(desk, data)
    assert sum(call[0] == "run" for call in desk.api.calls) == 1


def test_risk_lists_three_profiles_selects_with_cas_and_never_starts(desk):
    say(desk, "/risk")
    labels = {button["text"] for button in buttons(desk)}
    assert {"Выбрать: Низкий", "Выбрать: Средний", "Выбрать: Высокий"} <= labels
    old_high = find(desk, "Выбрать: Высокий")
    click(desk, "Выбрать: Средний")
    assert ("select", "medium", 0) in desk.api.calls
    assert desk.api.state["trading_settings"]["profile_id"] == "medium"
    assert callback(desk, old_high)
    assert sum(call[0] == "select" for call in desk.api.calls) == 1
    assert not any(call[0] in {"run", "autobot_preview"} for call in desk.api.calls)


def test_reset_is_explicit_selected_only_and_cas_protected(desk):
    say(desk, "/risk")
    click(desk, "Выбрать: Средний")
    click(desk, "Сбросить выбранный профиль")
    assert not any(call[0] == "reset" for call in desk.api.calls)
    data = click(desk, "Подтвердить сброс профиля")
    assert ("reset", "medium", 1) in desk.api.calls
    assert not callback(desk, data)
    assert sum(call[0] == "reset" for call in desk.api.calls) == 1
    assert not any(call[0] == "run" for call in desk.api.calls)


def test_real_api_without_a_binding_cannot_enable_manual_permissions(desk):
    say(desk, "/menu")
    desk.api.state.pop("trading_settings")
    data = desk.control._button("Разрешить", "exchange_enable")["callback_data"]
    assert callback(desk, data)
    assert not any(call[0] == "enable" for call in desk.api.calls)


def test_foreign_owner_cannot_use_a_valid_capability(desk):
    say(desk, "/run")
    data = find(desk, "Подтвердить запуск Walt")
    assert not callback(desk, data, actor=999)
    assert not any(call[0] == "run" for call in desk.api.calls)
