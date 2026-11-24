"""Synthetic position-clock/API separation and identity-bound close regressions."""

import copy
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_live_portfolio import PortfolioClient

from walt_breakout.config import load_config
from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def pipeline(tmp_path):
    cfg = load_config(ROOT / "config/paper.toml")
    cfg = replace(cfg, risk=replace(cfg.risk, max_positions=10))
    client = PortfolioClient()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    yield service, client
    service.shutdown()


def seed_positions(service, client, count=1, *, expired=False):
    now = millis()
    created_ms = now - (61 * 60_000 if expired else 0)
    created = datetime.fromtimestamp(created_ms / 1000, UTC).isoformat()
    client.positions = []
    for ident in range(count):
        symbol = "ETH" if ident == 0 else "SYNTHETIC" + str(ident)
        p = {
            "contract_id": ident,
            "contract_base_asset": symbol,
            "side": "long",
            "leverage": 1,
            "created_at": created,
            "value_base": "0.0001",
            "avg_entry_price": "100",
            "margin_quote": "0.01",
            "auto_close": {
                "stop_loss": {"trigger_price_quote": "98"},
                "take_profit": {"trigger_price_quote": "106"},
            },
        }
        client.positions.append(p)
        service._record(
            "pipeline-open-" + str(ident),
            "confirmed",
            {
                "kind": "open",
                "symbol": symbol,
                "side": "long",
                "contract_id": ident,
                "estimated_risk": "0.001",
                "position_created_at": created,
                "exposure_status": "open",
            },
        )
        with service._db() as db:
            db.execute(
                "UPDATE actions SET created_ms=? WHERE id=?",
                (created_ms, "pipeline-open-" + str(ident)),
            )
    service._account = {
        "available": client.balance,
        "currency": "USDT",
        "positions": copy.deepcopy(client.positions),
        "updated_ms": now,
    }
    service._publish_management()
    return copy.deepcopy(client.positions)


def due_results(service):
    context = service._inspection_context()
    return [service._inspect_position(p, context) for p in context["account"]["positions"]], context


def test_position_closed_when_price_returns_to_entry(pipeline):
    service, client = pipeline
    seed_positions(service, client)
    context = service._inspection_context()
    context["marks"] = {0: "99"}
    context["openings"][0]["summary"]["reference"] = "100"
    context["at_ms"] += 120_000  # past the noise window, well before max hold
    result = service._inspect_position(context["account"]["positions"][0], context)
    assert result["action"] == "close"
    assert "thesis_invalidated" in result["reason"]


def test_position_kept_while_price_holds_above_entry(pipeline):
    service, client = pipeline
    seed_positions(service, client)
    context = service._inspection_context()
    context["marks"] = {0: "101"}
    context["openings"][0]["summary"]["reference"] = "100"
    context["at_ms"] += 120_000
    result = service._inspect_position(context["account"]["positions"][0], context)
    assert result["action"] == "none"


def wait_until(predicate, timeout=1.8):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def test_slow_api_does_not_block_two_local_cycles_over_all_ten_positions(pipeline):
    service, client = pipeline
    seed_positions(service, client, 10)
    entered, release = threading.Event(), threading.Event()
    original = client.call
    active = {"current": 0, "peak": 0, "started": 0}
    lock = threading.Lock()

    def slow_read(name, args=None):
        if name == "balance_get":
            with lock:
                active["current"] += 1
                active["started"] += 1
                active["peak"] = max(active["peak"], active["current"])
            entered.set()
            try:
                assert release.wait(3)
            finally:
                with lock:
                    active["current"] -= 1
        return original(name, args)

    client.call = slow_read
    prior_success = service._sync_snapshot()["last_success_ms"]
    started = time.perf_counter()
    try:
        service.start_monitor()
        assert entered.wait(0.5)
        # Repeated start requests do not create additional account-read workers.
        service.start_monitor()
        service.start_monitor()
        assert wait_until(lambda: service._position_loop.snapshot()["completed_cycles"] >= 2)
        metrics = service._position_loop.snapshot()
        assert time.perf_counter() - started < 2
        assert metrics["checked_positions"] == metrics["total_positions"] == 10
        assert metrics["snapshot_age_ms"] >= 500
        assert not metrics["stale"]
        sync = service._sync_snapshot()
        assert sync["in_flight"] and sync["last_success_ms"] == prior_success
        assert active["started"] == active["peak"] == 1
        assert active["current"] == 1 and client.execute_count == 0
    finally:
        release.set()
        service._stop.set()


@pytest.mark.parametrize("invalid", ["stale", "old_generation", "disabled"])
def test_stale_or_old_generation_inspections_cannot_enqueue_exits(pipeline, invalid):
    service, client = pipeline
    seed_positions(service, client, expired=True)
    service._automatic = True
    results, context = due_results(service)
    assert results[0]["action"] == "close"
    metrics = {"stale": invalid == "stale"}
    if invalid == "old_generation":
        context["generation"] -= 1
    elif invalid == "disabled":
        context["automatic"] = False
    before_calls = len(client.calls)
    service._on_position_cycle(results, metrics, context)
    assert service._exit_jobs.empty() and not service._exit_keys
    assert len(client.calls) == before_calls and client.execute_count == 0


def test_repeated_due_inspections_enqueue_once_and_stop_discards_queued_job(pipeline):
    service, client = pipeline
    seed_positions(service, client, expired=True)
    service._automatic = True
    results, context = due_results(service)
    for _ in range(5):
        service._on_position_cycle(results, {"stale": False}, context)
    assert service._exit_jobs.qsize() == len(service._exit_keys) == 1
    service.disable()
    assert service._exit_jobs.empty() and not service._exit_keys
    assert service._exit_jobs.unfinished_tasks == 0
    assert client.execute_count == 0


def test_old_cached_revision_cannot_queue_close_after_new_publication(pipeline):
    service, client = pipeline
    seed_positions(service, client, expired=True)
    service._automatic = True
    results, context = due_results(service)
    service._publish_management()
    service._on_position_cycle(results, {"stale": False}, context)
    assert service._exit_jobs.empty() and client.execute_count == 0


def replacement_position(position):
    changed = copy.deepcopy(position)
    changed["created_at"] = datetime.fromtimestamp(millis() / 1000, UTC).isoformat()
    return changed


def test_queued_close_for_old_position_cannot_prepare_close_of_replacement(pipeline):
    service, client = pipeline
    old = seed_positions(service, client, expired=True)[0]
    service._automatic = True
    results, context = due_results(service)
    service._on_position_cycle(results, {"stale": False}, context)
    job = service._exit_jobs.get_nowait()
    client.positions = [replacement_position(old)]
    client.calls.clear()
    service._perform_queued_exit(job)
    assert not any(n == "perps_prepare_position_close" for n, _ in client.calls)
    assert client.execute_count == 0 and not service._exit_keys
    assert service._exit_jobs.unfinished_tasks == 0


def test_expected_identity_is_rechecked_before_preparing_close(pipeline):
    service, client = pipeline
    old = seed_positions(service, client, expired=True)[0]
    expected = {k: old[k] for k in ("contract_id", "created_at", "side")}
    client.positions = [replacement_position(old)]
    client.calls.clear()
    with pytest.raises(LiveBlocked, match="изменилась"):
        service.prepare_close("ETH", expected_position=expected)
    assert not any(n == "perps_prepare_position_close" for n, _ in client.calls)
    assert client.execute_count == 0


def test_close_preview_cannot_execute_against_replacement_in_same_contract(pipeline):
    service, client = pipeline
    old = seed_positions(service, client, expired=True)[0]
    preview = service.prepare_close("ETH")
    assert preview["expected_position"]["created_at"] == old["created_at"]
    client.positions = [replacement_position(old)]
    client.calls.clear()
    with pytest.raises(LiveBlocked, match="изменилась"):
        service.execute(preview["id"])
    assert client.execute_count == 0
    assert not any(n == "perps_execute_operation" for n, _ in client.calls)
