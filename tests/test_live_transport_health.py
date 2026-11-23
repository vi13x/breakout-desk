import pytest
from test_live_exchange import put_position
from test_live_portfolio import PortfolioClient

from walt_breakout.live_execution import LiveBlocked, LiveExecution


@pytest.fixture
def clocked_live(cfg, tmp_path, monkeypatch):
    clock = [1_800_000_000_000]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    monkeypatch.setattr("walt_breakout.live_execution.time.perf_counter", lambda: clock[0] / 1000)
    monkeypatch.setattr("test_live_portfolio.millis", lambda: clock[0])
    client = PortfolioClient()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    try:
        yield service, client, clock
    finally:
        service.shutdown()


@pytest.mark.parametrize("delay_stage", ["first_positions", "balance"])
def test_slow_successful_readback_does_not_look_fresh_for_new_entries(
    cfg, tmp_path, monkeypatch, delay_stage
):
    clock = [1_800_000_000_000]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    monkeypatch.setattr("walt_breakout.live_execution.time.perf_counter", lambda: clock[0] / 1000)
    client = PortfolioClient()
    original, delayed = client.call, [False]

    def slow(name, arguments=None):
        result = original(name, arguments)
        if not delayed[0] and (
            (delay_stage == "first_positions" and name == "perps_list_positions")
            or (delay_stage == "balance" and name == "balance_get")
        ):
            delayed[0] = True
            clock[0] += 6000
        return result

    client.call = slow
    service = LiveExecution(client, tmp_path, cfg)
    try:
        service.refresh()
        state = service.snapshot()
        sync = state["account_sync"]
        assert sync["last_success_ms"] == clock[0]
        assert sync["last_duration_ms"] >= 6000
        assert sync["new_entries_paused"]
        assert "дольше 5 секунд" in service.entry_blocker()
        if delay_stage == "balance":
            assert state["account"]["updated_ms"] == clock[0] - 6000
            assert sync["age_ms"] == 6000
        else:
            assert state["account"]["updated_ms"] == clock[0]
            assert sync["age_ms"] == 0
        client.call = original
        service.refresh()
        assert not service.snapshot()["account_sync"]["new_entries_paused"]
        assert all(
            not name.startswith("perps_prepare_") and name != "perps_execute_operation"
            for name, _arguments in client.calls
        )
    finally:
        service.shutdown()


@pytest.mark.parametrize(
    "response,requested,status",
    [
        ({"started": False, "status": "auth_required"}, False, "auth_required"),
        ({"started": False, "status": "cooldown"}, False, "cooldown"),
        ({"started": True, "status": "starting"}, True, "starting"),
    ],
)
def test_recovery_diagnostics_distinguish_a_request_from_auth_required_or_cooldown(
    cfg, tmp_path, monkeypatch, response, requested, status
):
    clock = [1_800_000_000_000]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    client = PortfolioClient()
    calls = []
    client.recover_connection = lambda read_only=True: calls.append(read_only) or response
    service = LiveExecution(client, tmp_path, cfg)
    try:
        clock[0] += 31_000
        service._last_recovery_at = -float("inf")
        assert service._request_health_recovery() is requested
        assert service.snapshot()["account_sync"]["recovery_status"] == status
        assert not service._request_health_recovery()
        assert calls == [True] and client.execute_count == 0
    finally:
        service.shutdown()


@pytest.mark.parametrize("slow_read", ["perps_list_positions", "balance_get"])
def test_a_slow_successful_account_batch_blocks_real_open_preparation(clocked_live, slow_read):
    service, client, clock = clocked_live
    original = client.call

    def slow(name, arguments=None):
        result = original(name, arguments)
        if name == slow_read:
            clock[0] += 6000
        return result

    client.call = slow
    with pytest.raises(LiveBlocked, match="устарели|задержано|паузе"):
        service.prepare_open("ETH", "long", "98", "106")
    assert service.snapshot()["account_sync"]["new_entries_paused"]
    assert not any(name.startswith("perps_prepare_") for name, _ in client.calls)
    assert client.execute_count == 0


@pytest.mark.parametrize("phase", ["preview", "execute"])
def test_last_price_read_cannot_age_out_the_account_then_open_with_that_old_balance(
    clocked_live, phase
):
    service, client, clock = clocked_live
    prepared = service.prepare_open("ETH", "long", "98", "106") if phase == "execute" else None
    client.calls.clear()
    original = client.call

    def slow_rate(name, arguments=None):
        result = original(name, arguments)
        if name == "perps_latest_rate":
            clock[0] += 6000
        return result

    client.call = slow_rate
    with pytest.raises(LiveBlocked, match="устарели|задержано|паузе"):
        if phase == "preview":
            service.prepare_open("ETH", "long", "98", "106")
        else:
            service.execute(prepared["id"])
    assert any(name == "perps_latest_rate" for name, _ in client.calls)
    assert not any(name.startswith("perps_prepare_") for name, _ in client.calls)
    assert client.execute_count == 0


@pytest.mark.parametrize("operation", ["close", "protection"])
def test_a_slow_account_batch_does_not_block_explicit_risk_reducing_operations(
    clocked_live, operation
):
    service, client, clock = clocked_live
    put_position(client)
    original = client.call

    def slow_balance(name, arguments=None):
        result = original(name, arguments)
        if name == "balance_get":
            clock[0] += 6000
        return result

    client.call = slow_balance
    prepared = (
        service.prepare_close("ETH")
        if operation == "close"
        else service.prepare_protection("ETH", "99")
    )
    assert prepared["kind"] == operation
    assert service.snapshot()["account_sync"]["new_entries_paused"]
    assert service.execute(prepared["id"])["ok"]
    assert client.execute_count == 1
