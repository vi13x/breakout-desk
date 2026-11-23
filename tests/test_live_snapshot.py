"""Coherent account readback while fills can settle asynchronously."""

import copy
from dataclasses import replace
from pathlib import Path

import pytest
from test_live_portfolio import PortfolioClient, own_position

from walt_breakout.config import load_config
from walt_breakout.live_execution import LiveBlocked, LiveExecution


class ChangingClient(PortfolioClient):
    def __init__(self):
        super().__init__()
        self.change_after_balance = None

    def call(self, name, args=None):
        result = super().call(name, args)
        if name == "balance_get" and self.change_after_balance:
            change, self.change_after_balance = self.change_after_balance, None
            change()
        return result


@pytest.fixture
def snapshot_service(tmp_path):
    cfg = load_config(Path(__file__).resolve().parents[1] / "config/paper.toml")
    cfg = replace(cfg, risk=replace(cfg.risk, max_positions=3))
    client = ChangingClient()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    yield service, client
    service.shutdown()


def prepare_calls(client):
    return sum(name == "perps_prepare_order_place" for name, _ in client.calls)


def test_fill_between_balance_and_position_reads_blocks_until_stable(snapshot_service):
    service, client = snapshot_service
    position = own_position(service, client)
    client.positions = []
    client.balance = "5"
    service.refresh()
    before = prepare_calls(client)

    def fill():
        client.positions = [copy.deepcopy(position)]
        client.balance = "4.8"

    client.change_after_balance = fill
    with pytest.raises(LiveBlocked, match="согласованный снимок"):
        service.prepare_open("SOL", "long", "98", "106")
    assert prepare_calls(client) == before and client.execute_count == 0
    assert service.snapshot()["account"]["positions"] == []
    # A later coherent snapshot sees committed margin once, permitting a new plan.
    preview = service.prepare_open("SOL", "long", "98", "106")
    assert preview["amount"]
    assert service._portfolio("SOL")["capital"] == 5
    assert client.execute_count == 0


def test_close_between_reads_blocks_then_stable_closed_evidence_releases_reservation(
    snapshot_service,
):
    service, client = snapshot_service
    position = own_position(service, client)
    before = prepare_calls(client)

    def close():
        client.closed = [copy.deepcopy(position)]
        client.positions = []
        client.balance = "5"

    client.change_after_balance = close
    with pytest.raises(LiveBlocked, match="согласованный снимок"):
        service.prepare_open("SOL", "long", "98", "106")
    assert prepare_calls(client) == before and client.execute_count == 0
    assert len(service.snapshot()["account"]["positions"]) == 1
    preview = service.prepare_open("SOL", "long", "98", "106")
    assert preview["amount"] and not service._open_records()
    assert client.execute_count == 0


def test_same_positions_in_different_order_are_a_coherent_snapshot(snapshot_service):
    service, client = snapshot_service
    own_position(service, client)
    own_position(service, client, "SOL")
    expected = copy.deepcopy(list(reversed(client.positions)))
    client.change_after_balance = lambda: client.positions.reverse()
    service.refresh()
    assert service.snapshot()["account"]["positions"] == expected
    preview = service.prepare_open("BTC", "long", "98", "106")
    assert preview["amount"] and client.execute_count == 0
