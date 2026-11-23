"""The connection dialog must expose transport state instead of stale account text."""

from types import SimpleNamespace

import pytest

from walt_breakout.terminal import TerminalApi


@pytest.mark.parametrize("status", ["connecting", "error", "auth_required", "degraded"])
def test_onboarding_keeps_connection_progress_or_error_visible(status):
    connection = {
        "status": status,
        "connected": status == "degraded",
        "message": "Подключение Walt не завершено (LocalProtocolError).",
    }
    api = TerminalApi.__new__(TerminalApi)
    api._walt = SimpleNamespace(snapshot=lambda: connection)
    api._live = SimpleNamespace(snapshot=lambda: {"message": "Счёт ещё не проверен"})
    api.trading_settings = lambda: {}
    api._secure_resume = lambda: False

    result = api.onboarding_state()["result"]
    assert result["message"] == connection["message"]
    assert result["connection_status"] == status
    assert result["account_ready"] is False


def test_connected_onboarding_keeps_current_account_message():
    api = TerminalApi.__new__(TerminalApi)
    api._walt = SimpleNamespace(
        snapshot=lambda: {"connected": True, "status": "connected", "message": "Walt подключён"}
    )
    api._live = SimpleNamespace(snapshot=lambda: {"message": "Сверяем счёт агента"})
    api.trading_settings = lambda: {}
    api._secure_resume = lambda: True

    result = api.onboarding_state()["result"]
    assert result["message"] == "Сверяем счёт агента"
    assert result["connected"] is True
    assert result["resume_available"] is True
