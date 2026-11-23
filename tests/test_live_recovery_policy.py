"""Read-only recovery and immutable policy/health checks with inert Walt replies."""

import json
from dataclasses import replace

import pytest
from test_live_exchange import put_position
from test_live_execution import Client, writes
from test_live_position_pipeline import seed_positions

from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis
from walt_breakout.position_policy import capture_position_policy, recorded_position_policy


@pytest.fixture
def venue(cfg, tmp_path):
    client = Client()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    yield service, client
    service.shutdown()


def unresolved(service, **values):
    service._record(
        "unknown",
        "uncertain",
        {"kind": "open", "symbol": "ETH", "contract_id": 0, "side": "long", **values},
    )
    service._uncertain = True
    service.disable()


def test_recovery_confirms_only_a_matching_terminal_order_id_and_never_rearms(venue):
    service, client = venue
    unresolved(service, order_id="order-1")
    client.calls.clear()
    result = service.reconcile_uncertain()
    assert result["remaining"] == 0 and not result["uncertain"]
    assert result["outcomes"][0]["outcome"] == "confirmed"
    assert not result["automatic_resume"]
    assert not service.snapshot()["enabled"] and not service.snapshot()["automatic"]
    assert [name for name, _ in client.calls] == ["perps_get_order"]
    assert not writes(client)


def test_similar_positions_without_order_id_do_not_clear_uncertainty(venue):
    service, client = venue
    put_position(client)
    unresolved(service)
    client.calls.clear()
    result = service.reconcile_uncertain()
    assert result["remaining"] == 1 and result["uncertain"]
    assert result["outcomes"][0]["outcome"] == "still_unknown"
    assert all(name in {"perps_list_orders", "perps_list_positions"} for name, _ in client.calls)
    assert not writes(client)


@pytest.mark.parametrize(
    "status,expected",
    [("failed", "rejected"), ("canceled", "rejected"), ("processing", "still_unknown")],
)
def test_recovery_handles_verified_rejection_or_a_still_processing_order(venue, status, expected):
    service, client = venue
    unresolved(service, order_id="verified")
    original = client.call
    client.call = (
        lambda name, args=None: {"order": {"id": "verified", "status": status}}
        if name == "perps_get_order"
        else original(name, args)
    )
    result = service.reconcile_uncertain()
    assert result["outcomes"][0]["outcome"] == expected
    assert result["uncertain"] is (expected == "still_unknown")
    assert not writes(client)


def test_mismatched_order_id_and_corrupt_records_remain_blocked(venue):
    service, client = venue
    unresolved(service, order_id="wrong-id")
    assert service.reconcile_uncertain()["uncertain"]
    with service._db() as db:
        db.execute("UPDATE actions SET summary='null' WHERE id='unknown'")
    snapshot = service.snapshot()
    assert snapshot["history"][0]["record_corrupt"] is True
    result = service.reconcile_uncertain()
    assert result["uncertain"] and result["items"][0]["record_corrupt"]
    assert not writes(client)


@pytest.mark.parametrize("new_hold,expired,action", [(1, False, "none"), (120, True, "close")])
def test_existing_positions_keep_their_original_holding_policy(venue, new_hold, expired, action):
    service, client = venue
    seed_positions(service, client, expired=expired)
    service.config = replace(
        service.config, risk=replace(service.config.risk, max_hold_minutes=new_hold)
    )
    context = service._inspection_context()
    result = service._inspect_position(context["account"]["positions"][0], context)
    assert result["action"] == action
    opening = next(iter(context["openings"].values()))
    assert recorded_position_policy(opening["summary"])["risk"]["max_hold_minutes"] == 60


def test_invalid_or_missing_historical_policy_does_not_adopt_the_current_profile(venue):
    service, client = venue
    seed_positions(service, client, expired=True)
    context = service._inspection_context()
    opening = next(iter(context["openings"].values()))
    opening["summary"].pop("position_policy")
    result = service._inspect_position(context["account"]["positions"][0], context)
    assert result["action"] == "none" and result["reason"] == "legacy_or_corrupt_position_policy"
    policy = capture_position_policy(service.config)
    policy["risk"]["max_hold_minutes"] = 1
    assert recorded_position_policy({"position_policy": policy}) is None


def test_corrupt_current_policy_blocks_entries_but_allows_explicit_risk_reducing_close(venue):
    service, client = venue
    service.set_policy_validator(lambda: False)
    before = len(client.calls)
    with pytest.raises(LiveBlocked, match="Политика"):
        service.prepare_open("ETH", "long", "98", "106")
    assert len(client.calls) == before
    put_position(client)
    preview = service.prepare_close("ETH")
    assert preview["kind"] == "close" and not writes(client)


def test_policy_context_requires_stopped_state_and_is_frozen_into_new_previews(venue):
    service, client = venue
    context = {"revision": 2, "profile_id": "low", "fingerprint": "a" * 64}
    with pytest.raises(LiveBlocked):
        service.set_policy_context(context)
    service.disable()
    service.set_policy_context(context)
    service.enable("ВКЛЮЧИТЬ WALT")
    preview = service.prepare_open("ETH", "long", "98", "106")
    assert preview["policy_context"] == context
    assert preview["position_policy"]["context"] == context
    assert service.snapshot()["policy_context"] == context
    assert not writes(client)


def test_failed_read_has_sanitized_health_diagnostics_and_read_only_recovery(venue, monkeypatch):
    service, client = venue
    clock = [millis()]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    original = client.call
    secret = "private-sensitive-transport-detail"

    def failure(name, args=None):
        raise OSError(secret)

    client.call = failure
    clock[0] += 31_000
    with pytest.raises(OSError):
        service.refresh()
    state = service.snapshot()["account_sync"]
    assert state["last_attempt_ms"] == clock[0]
    assert state["last_error_class"] == "OSError"
    assert state["last_error_code"] == "read_timeout_or_transport"
    assert state["new_entries_paused"] and not state["in_flight"]
    assert secret not in json.dumps(service.snapshot())
    recoveries = []
    client.recover_connection = lambda read_only=True: recoveries.append(read_only) or True
    assert service._request_health_recovery()
    assert not service._request_health_recovery()
    assert recoveries == [True] and not writes(client)
    client.call = original
    service.refresh()
    state = service.snapshot()["account_sync"]
    assert state["last_error_code"] is None and not state["new_entries_paused"]
    assert state["last_success_ms"] == clock[0]
