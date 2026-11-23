from dataclasses import replace
from unittest.mock import patch

import pytest

from walt_breakout.approval_demo import run_approval_demo
from walt_breakout.store import read_events, read_status


def test_offline_demo_opens_and_closes_virtual_trade_without_network(cfg, tmp_path):
    ledger = tmp_path / "approval-demo.sqlite3"
    with patch("socket.socket", side_effect=AssertionError("Network forbidden in this demo")):
        report = run_approval_demo(cfg, ledger)
    assert report["approved"] is True
    assert report["mode"] == "paper" and report["synthetic_data"] is True
    assert report["real_orders"] == 0 and not report["network_used"]
    assert not report["llm_used"] and not report["telegram_used"]
    assert report["virtual_opens"] == report["virtual_closes"] == 1
    assert report["remaining_virtual_positions"] == 0
    assert not cfg.state_path.exists()
    assert [e["type"] for _, e in read_events(ledger)] == [
        "paper_preview",
        "paper_automatic_policy_decision",
        "paper_open",
        "paper_close",
    ]
    assert report["events"][1]["user_confirmation"] is False
    preview = report["events"][0]["position"]
    assert preview["opened_ms"] == preview["last_cost_ms"]
    assert preview["funding"] == "0"
    assert not read_status(ledger)["positions"]


def test_demo_preserves_external_exposure_guard(cfg, tmp_path):
    cfg = replace(cfg, external=replace(cfg.external, block_new_entries=True))
    report = run_approval_demo(cfg, tmp_path / "guarded-demo.sqlite3")
    assert not report["approved"]
    assert report["rejection_reason"] == "external_account_not_reconciled"
    assert report["virtual_opens"] == report["virtual_closes"] == 0
    assert report["initial_virtual_balance"] == report["final_virtual_cash"]


def test_demo_preserves_kill_switch(cfg, tmp_path):
    cfg.kill_file.write_text("STOP")
    report = run_approval_demo(cfg, tmp_path / "stopped-demo.sqlite3")
    assert not report["approved"] and report["rejection_reason"] == "kill_switch"


def test_demo_refuses_original_paper_ledger(cfg):
    with pytest.raises(ValueError, match="separate demo ledger"):
        run_approval_demo(cfg, cfg.state_path)
    assert not cfg.state_path.exists()


def test_demo_never_overwrites_previous_run(cfg, tmp_path):
    ledger = tmp_path / "approval-demo.sqlite3"
    run_approval_demo(cfg, ledger)
    before = ledger.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        run_approval_demo(cfg, ledger)
    assert ledger.read_bytes() == before
