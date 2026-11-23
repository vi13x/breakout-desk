"""Keep Python startup compatible with the private Go egress policy."""

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from walt_breakout.terminal import TerminalApi

PROJECT = Path(__file__).resolve().parents[1]


def test_all_telegram_control_methods_are_admitted_by_go_egress():
    source = PROJECT / "src/walt_breakout/telegram_control.py"
    used = {
        node.args[0].value
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_request"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }
    policy = (PROJECT / "network/internal/egress/egress.go").read_text(encoding="utf-8")
    block = re.search(r"var telegramMethods = map\[string\]bool\{(.*?)\n\}", policy, re.S)
    assert block is not None
    allowed = set(re.findall(r'"([A-Za-z0-9_]+)"\s*:\s*true', block.group(1)))
    assert "getWebhookInfo" in used
    assert used <= allowed, f"Telegram methods blocked by Go: {sorted(used - allowed)}"
    assert not {"setWebhook", "deleteWebhook", "logOut", "close"} & allowed


@pytest.mark.parametrize("exception", [ValueError, RuntimeError, OSError])
def test_terminal_exposes_sanitized_startup_stage_instead_of_wrong_token_hint(exception):
    message = "Не удалось проверить webhook Telegram. Проверьте соединение."

    def fail(*args):
        raise exception("private credential must not appear")

    api = TerminalApi.__new__(TerminalApi)
    api._remote = SimpleNamespace(
        enable=fail,
        snapshot=lambda: {"status": "error", "stage": "getWebhookInfo", "message": message},
    )
    api._token = lambda _: "inert-test-token"
    result = api.telegram_control(True, "1")
    assert result["ok"] is False and result["message"] == message
    assert result["remote"]["stage"] == "getWebhookInfo"
    assert "private credential" not in repr(result)


def test_invalid_owner_keeps_validation_hint_without_stale_remote_state():
    def invalid(*args):
        raise ValueError("owner is invalid")

    api = TerminalApi.__new__(TerminalApi)
    api._remote = SimpleNamespace(
        enable=invalid, snapshot=lambda: {"status": "stopped", "message": "Пульт выключен"}
    )
    api._token = lambda _: "inert-test-token"
    result = api.telegram_control(True, "invalid")
    assert result["ok"] is False
    assert "числовой ID" in result["message"]


def test_disable_failure_does_not_misreport_token_or_old_startup_failure():
    def fail():
        raise OSError("private details")

    api = TerminalApi.__new__(TerminalApi)
    api._remote = SimpleNamespace(disable=fail)
    assert api.telegram_control(False) == {
        "ok": False,
        "message": "Не удалось отключить Telegram-пульт.",
    }


def test_duplicate_enable_preserves_running_status_and_exposes_safe_warning():
    message = "Telegram-пульт уже работает. Откройте /menu в своём боте."

    def duplicate(*args):
        raise ValueError("private details")

    api = TerminalApi.__new__(TerminalApi)
    api._remote = SimpleNamespace(
        enable=duplicate,
        snapshot=lambda: {
            "status": "running",
            "running": True,
            "error_code": "already_running",
            "message": message,
        },
    )
    api._token = lambda _: "inert-test-token"
    result = api.telegram_control(True, "1")
    assert result["ok"] is False and result["message"] == message
    assert result["remote"]["running"] is True
