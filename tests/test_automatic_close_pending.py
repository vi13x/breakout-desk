"""An old time-exit job cannot duplicate a newer manual operation in flight."""

from pathlib import Path

import pytest
from test_live_portfolio import PortfolioClient, own_position

from walt_breakout.config import load_config
from walt_breakout.live_execution import LiveBlocked, LiveExecution


@pytest.fixture
def live(tmp_path):
    cfg = load_config(Path(__file__).resolve().parents[1] / "config/paper.toml")
    client = PortfolioClient()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    # Exercise the serialized job handler without starting clock/action threads.
    service._automatic = True
    position = own_position(service, client)
    original = client.call

    def still_processing(name, args=None):
        if name == "perps_get_order":
            client.calls.append((name, dict(args or {})))
            return {"order": {"id": args["orderId"], "status": "processing"}}
        return original(name, args)

    client.call = still_processing
    yield service, client, position
    service.shutdown()


def submitted_manual(service, kind):
    service._record(
        "newer-manual-intent",
        "submitted",
        {
            "kind": kind,
            "symbol": "ETH",
            "contract_id": 0,
            "order_id": "manual-order-still-processing",
        },
    )


@pytest.mark.parametrize("manual_kind", ["close", "protection"])
def test_queued_exit_does_not_prepare_after_manual_operation_became_pending(live, manual_kind):
    service, client, position = live
    # The clock queued this while in_flight was false; a manual action won the
    # operation lock before the action worker started this old queued item.
    key = (service._generation, 0, position["created_at"])
    job = {
        "key": key,
        "generation": service._generation,
        "symbol": "ETH",
        "contract_id": 0,
        "side": "long",
        "created_at": position["created_at"],
    }
    service._exit_jobs.put_nowait(job)
    service._exit_keys.add(key)
    submitted_manual(service, manual_kind)
    service._perform_queued_exit(service._exit_jobs.get_nowait())
    assert not any(name == "perps_prepare_position_close" for name, _ in client.calls)
    assert client.execute_count == 0
    assert key not in service._exit_keys
    assert service._exit_jobs.unfinished_tasks == 0
    with service._db() as db:
        assert db.execute(
            "SELECT state FROM actions WHERE id='newer-manual-intent'"
        ).fetchone() == ("submitted",)


def test_automatic_close_rechecks_pending_intents_after_preview_and_before_execute(live):
    service, client, position = live
    identity = {k: position[k] for k in ("contract_id", "created_at", "side")}
    preview = service.prepare_close("ETH", expected_position=identity, automatic=True)
    assert preview["kind"] == "close"
    submitted_manual(service, "protection")
    with pytest.raises(LiveBlocked):
        service.execute(preview["id"], automatic=True, policy_generation=service._generation)
    assert client.execute_count == 0
    assert not any(name == "perps_execute_operation" for name, _ in client.calls)
    with service._db() as db:
        assert db.execute(
            "SELECT state FROM actions WHERE id='newer-manual-intent'"
        ).fetchone() == ("submitted",)
        assert db.execute("SELECT COUNT(*) FROM actions WHERE state='executing'").fetchone() == (0,)
