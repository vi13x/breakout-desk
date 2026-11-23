import asyncio
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from walt_breakout.desktop_core import DesktopController, valid_chat_id, valid_token
from walt_breakout.notify import TelegramNotifier

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456789:" + "a" * 35


@pytest.fixture
def controller(tmp_path):
    (tmp_path / "config").mkdir()
    for name in ("paper.toml", "paper-isolated.toml"):
        shutil.copyfile(ROOT / "config" / name, tmp_path / "config" / name)
    return DesktopController(tmp_path)


def wait_until(predicate, timeout=3):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Background job did not complete")


def test_settings_default_no_secret_remembering(controller):
    settings = controller.load_settings()
    assert settings["profile"] == "guarded"
    assert not settings["remember_token"] and settings["token"] == ""
    controller.save_settings({"profile": "isolated", "token": TOKEN, "chat_id": "123"})
    raw = controller.settings_path.read_text()
    assert TOKEN not in raw and "token_dpapi" not in raw
    assert controller.load_settings()["profile"] == "isolated"


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows only")
def test_token_roundtrip_dpapi_never_plaintext(controller):
    controller.save_settings({"token": TOKEN, "remember_token": True, "chat_id": "123"})
    raw = controller.settings_path.read_text()
    assert TOKEN not in raw and "token_dpapi" in raw
    assert controller.load_settings()["token"] == TOKEN
    controller.save_settings({"remember_token": False, "token": TOKEN})
    assert "token_dpapi" not in controller.settings_path.read_text()


def test_corrupt_token_settings_fail_closed(controller):
    controller.settings_path.write_text(json.dumps({"remember_token": True, "token_dpapi": "bad!"}))
    assert controller.load_settings()["token"] == ""


def test_paper_only_profiles_and_missing_chat_rejected(controller):
    with pytest.raises(ValueError):
        controller.start("live")
    with pytest.raises(ValueError, match="Chat ID"):
        controller.start("isolated", telegram_enabled=True, token=TOKEN)
    assert not controller.get_snapshot()["running"]


def test_worker_callbacks_and_cancellation_without_global_env(controller, monkeypatch):
    captured = {}

    async def fake_run(cfg, logger, **kwargs):
        captured.update(kwargs)
        assert cfg.state_path.is_absolute() and cfg.state_path.parent == controller.data_dir
        kwargs["on_event"]({"type": "feed_up"})
        kwargs["on_status"](
            {
                "connected": True,
                "prices": {"BTC": "64000"},
                "account": {"cash": "5", "positions": {}},
                "equity": "5",
            }
        )
        try:
            await asyncio.Future()
        finally:
            captured["cancelled"] = True

    monkeypatch.setattr("walt_breakout.desktop_core.run_bot", fake_run)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unrelated-value")
    assert controller.start("isolated", True, TOKEN, "123")
    assert not controller.start("isolated")
    wait_until(lambda: controller.get_snapshot()["prices"].get("BTC") == "64000")
    assert captured["telegram_token"] == TOKEN and captured["telegram_chat_id"] == "123"
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "unrelated-value"
    assert controller.stop()
    wait_until(lambda: not controller.get_snapshot()["running"])
    assert captured["cancelled"]
    assert controller.get_snapshot()["status"] == "Остановлен"


def test_worker_error_is_redacted(controller, monkeypatch):
    async def fake_run(cfg, logger, **kwargs):
        kwargs["on_event"]({"type": "error", "value": TOKEN})
        logger.error("secret is " + TOKEN)
        raise OSError("https://example.org/bot" + TOKEN)

    monkeypatch.setattr("walt_breakout.desktop_core.run_bot", fake_run)
    controller.start("isolated", False, TOKEN)
    wait_until(lambda: not controller.get_snapshot()["running"])
    assert TOKEN not in json.dumps(controller.get_snapshot())
    assert TOKEN not in json.dumps(controller.get_events())
    assert TOKEN not in (controller.project_root / "logs/desktop/isolated/bot.jsonl").read_text()


def test_getme_with_no_chat_does_not_claim_notifications_ready(controller, monkeypatch):
    calls = []

    def fake_post(url, body, **kwargs):
        calls.append(url.rsplit("/", 1)[1])
        return {"ok": True, "result": {"username": "test_paper_bot"}}

    monkeypatch.setattr("walt_breakout.desktop_core.post_json", fake_post)
    controller.test_telegram(TOKEN)
    wait_until(lambda: not controller.get_snapshot()["telegram"]["busy"])
    result = controller.get_snapshot()["telegram"]
    assert result["verified"] and not result["ready"] and not result["ok"]
    assert "Chat ID" in result["message"]
    assert calls == ["getMe"]


def test_get_updates_selects_private_start_without_sending(controller, monkeypatch):
    calls = []

    def fake_post(url, body, **kwargs):
        method = url.rsplit("/", 1)[1]
        calls.append(method)
        if method == "getMe":
            return {"ok": True, "result": {"username": "test_paper_bot"}}
        return {
            "ok": True,
            "result": [
                {"message": {"text": "/start", "chat": {"type": "group", "id": -1}}},
                {"message": {"text": "/start", "chat": {"type": "private", "id": 123}}},
                {"message": {"text": "secret content", "chat": {"type": "private", "id": 456}}},
            ],
        }

    monkeypatch.setattr("walt_breakout.desktop_core.post_json", fake_post)
    controller.detect_telegram_chat(TOKEN)
    wait_until(lambda: not controller.get_snapshot()["telegram"]["busy"])
    assert controller.get_snapshot()["telegram"]["chat_id"] == "123"
    assert calls == ["getMe", "getUpdates"]
    assert "secret content" not in json.dumps(controller.get_events())


def test_network_error_never_leaks_url_or_token(controller, monkeypatch):
    def fake_post(url, body, **kwargs):
        raise OSError(url)

    monkeypatch.setattr("walt_breakout.desktop_core.post_json", fake_post)
    controller.test_telegram(TOKEN)
    wait_until(lambda: not controller.get_snapshot()["telegram"]["busy"])
    result = controller.get_snapshot()["telegram"]
    assert not result["ok"] and not result["verified"]
    assert TOKEN not in json.dumps(result) and "https://" not in json.dumps(result)


def test_demo_is_independent_of_selected_paper_account(controller):
    assert controller.run_demo()
    wait_until(lambda: not controller.get_snapshot()["running"])
    result = controller.get_snapshot()["demo"]
    assert result["real_orders"] == 0 and not result["network_used"]
    assert result["virtual_opens"] == result["virtual_closes"] == 1
    assert not (controller.data_dir / "guarded.sqlite3").exists()


def test_telegram_notifier_direct_credentials_do_not_mutate_environment(tmp_path, monkeypatch):
    import logging

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "environment-token")
    notifier = TelegramNotifier(True, logging.getLogger("test"), token=TOKEN, chat_id="123")
    assert notifier.token == TOKEN and notifier.chat_id == "123"
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "environment-token"


def test_url_and_chat_validation():
    assert valid_token(TOKEN) and not valid_token(TOKEN + "/getUpdates")
    assert valid_chat_id("-1234567") and valid_chat_id("@testchannel")
    assert not valid_chat_id("123&other=1")


@pytest.mark.parametrize("stage", ["startup", "shutdown"])
def test_runtime_releases_ledger_if_desktop_callback_fails(cfg, account, monkeypatch, stage):
    import logging

    from walt_breakout.runtime import run_bot
    from walt_breakout.store import Store

    class OfflineFeed:
        def __init__(self, *args):
            pass

        async def run(self):
            await asyncio.Future()

        def health(self):
            return {"connected": False, "entries_ready": False, "message_age_seconds": None}

    def fail(event):
        if event["type"] == stage:
            raise RuntimeError("desktop callback failed")

    monkeypatch.setattr("walt_breakout.runtime.HyperliquidFeed", OfflineFeed)
    with pytest.raises(RuntimeError, match="desktop callback"):
        asyncio.run(run_bot(cfg, logging.getLogger("test"), duration=0.01, on_event=fail))
    store = Store(cfg.state_path, cfg.state_identity, account)
    store.close()
