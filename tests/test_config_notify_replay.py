import asyncio

import pytest
from conftest import ROOT

from walt_breakout.adapters.walt import WaltExecutionAdapter, WaltIntegrationBlocked
from walt_breakout.config import load_config
from walt_breakout.logging_setup import redact, setup_logging
from walt_breakout.models import dec
from walt_breakout.notify import TelegramNotifier
from walt_breakout.replay import load_csv, make_demo, replay


def test_default_config_is_guarded_paper():
    cfg = load_config(ROOT / "config/paper.toml")
    assert cfg.initial_balance == dec("5")
    assert cfg.external.block_new_entries
    assert cfg.external.known_open_symbols == ("SOL", "HYPE")
    assert cfg.risk.leverage == 1


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('mode = "paper"', 'mode = "live"'),
        ("leverage = 1", "leverage = 5"),
        ('per_trade_pct = "0.005"', 'per_trade_pct = "NaN"'),
        ("max_positions = 1", "max_positions = -1"),
        ("block_new_entries = true", 'block_new_entries = "false"'),
        ("atr_period = 14", "atr_period = 0"),
        ("max_quote_age_ms = 5000", "max_quote_age_ms = 0"),
        ('fee_rate = "0.0009"', 'fee_rate = "-0.1"'),
        ('min_qty = "0.055"', 'min_qty = "0"'),
        ('qty_step = "0.001"', "# qty_step missing"),
        ("[markets.SOL]", "[markets.SOLL]"),
        ('symbols = ["BTC", "ETH", "SOL", "HYPE"]', 'symbols = [["BTC"]]'),
    ],
)
def test_dangerous_or_invalid_config_rejected(tmp_path, before, after):
    text = (ROOT / "config/paper.toml").read_text()
    path = tmp_path / "bad.toml"
    path.write_text(text.replace(before, after), encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(path)


def test_unknown_config_keys_rejected(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text((ROOT / "config/paper.toml").read_text() + "\n[risks]\ntypo = 1\n")
    with pytest.raises(ValueError, match="Unknown"):
        load_config(path)


def test_walt_adapter_has_no_live_escape_hatch():
    with pytest.raises(WaltIntegrationBlocked):
        WaltExecutionAdapter(api_key="not-a-key", approved=True)


def test_tokens_redacted(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "12345:secret_value")
    assert "secret_value" not in redact(
        "https://api.telegram.org/bot12345:secret_value/sendMessage"
    )


def test_telegram_missing_credentials_fails_clearly(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with pytest.raises(ValueError, match="missing"):
        TelegramNotifier(True, setup_logging(tmp_path))


def test_telegram_failure_does_not_crash_market_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "12345:test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")

    def fail(*args, **kwargs):
        raise OSError("secret must not be logged")

    monkeypatch.setattr("walt_breakout.notify.post_json", fail)

    async def scenario():
        notifier = TelegramNotifier(True, setup_logging(tmp_path))
        task = asyncio.create_task(notifier.run())
        notifier.enqueue({"type": "paper_open"})
        await asyncio.wait_for(notifier.queue.join(), timeout=2)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert "secret must" not in (tmp_path / "bot.jsonl").read_text()


def test_notification_queue_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "12345:test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    notifier = TelegramNotifier(True, setup_logging(tmp_path))
    for _ in range(105):
        notifier.enqueue({"type": "paper_open"})
    assert notifier.queue.qsize() == 100


def test_full_offline_demo_and_replay_no_overwrite(cfg, tmp_path):
    path = tmp_path / "demo.csv"
    ledger = tmp_path / "replay.sqlite3"
    make_demo(path)
    report = replay(cfg, path, ledger)
    assert report["opens"] >= 1 and report["closes"] == report["opens"]
    assert report["synthetic_data"] is True
    assert report["cash"] != dec("5")
    with pytest.raises(ValueError, match="already exists"):
        replay(cfg, path, ledger)


def test_guarded_profile_replay_never_opens(tmp_path):
    path = tmp_path / "demo.csv"
    make_demo(path)
    cfg = load_config(ROOT / "config/paper.toml")
    report = replay(cfg, path, tmp_path / "guarded.sqlite3")
    assert report["opens"] == 0 and report["skipped_entries"] > 0


def test_csv_missing_minute_rejected(tmp_path):
    path = tmp_path / "gapped.csv"
    make_demo(path)
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:20] + lines[21:]))
    with pytest.raises(ValueError, match="contiguous"):
        load_csv(path, ("SOL",))
