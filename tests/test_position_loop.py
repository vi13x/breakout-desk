import copy
import threading
import time

import pytest

from walt_breakout.position_loop import PositionCheckLoop


def source(count=10, stamp=None):
    return {
        "account": {
            "positions": [{"contract_id": i} for i in range(count)],
            "updated_ms": time.time_ns() // 1_000_000 if stamp is None else stamp,
        },
        "generation": 4,
        "automatic": True,
    }


def test_all_ten_positions_finish_one_cycle_and_callbacks_cannot_mutate_source():
    context = source()
    original = copy.deepcopy(context)
    delivered = []

    def check(position, snapshot):
        ident = position["contract_id"]
        position["contract_id"] = -1
        snapshot["account"]["positions"].clear()
        return {"contract_id": ident, "ok": True}

    def consume(results, metrics, snapshot):
        delivered.append((results, metrics, snapshot))
        snapshot["account"]["positions"].clear()

    loop = PositionCheckLoop(lambda: context, check, consume)
    try:
        metrics = loop.tick()
        assert metrics["checked_positions"] == metrics["total_positions"] == 10
        assert metrics["completed_cycles"] == 1 and not metrics["pending"]
        assert not metrics["stale"] and metrics["elapsed_ms"] < 800
        assert [r["contract_id"] for r in delivered[0][0]] == list(range(10))
        assert context == original
    finally:
        loop.stop()


def test_slow_batch_is_bounded_coalesced_and_never_resubmitted():
    entered, release = threading.Event(), threading.Event()
    active, peak, calls = 0, 0, []
    lock = threading.Lock()
    delivered = []

    def check(position, context):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            calls.append(position["contract_id"])
        entered.set()
        assert release.wait(3)
        with lock:
            active -= 1
        return {"ok": True}

    loop = PositionCheckLoop(
        lambda: source(),
        check,
        lambda *args: delivered.append(args),
        interval_seconds=0.1,
        workers=2,
    )
    try:
        loop.tick()
        assert entered.is_set()
        for _ in range(12):
            loop.tick()
        assert loop.snapshot()["cycles"] == 1
        assert loop.snapshot()["overruns"] == 1
        assert loop.snapshot()["skipped_ticks"] == 12
        assert len(calls) == peak == 2
        release.set()
        deadline = time.monotonic() + 2
        while loop.snapshot()["pending"] and time.monotonic() < deadline:
            loop.tick()
            time.sleep(0.005)
        assert loop.snapshot()["completed_cycles"] == 1
        assert sorted(calls) == list(range(10))
        assert peak <= 2 and len(delivered) == 1
    finally:
        release.set()
        loop.stop()


@pytest.mark.parametrize("stamp", [0, -1, "bad", True])
def test_missing_or_stale_timestamp_is_reported_without_financial_effects(stamp):
    delivered = []
    loop = PositionCheckLoop(
        lambda: source(2, stamp), lambda p, c: {"ok": True}, lambda *args: delivered.append(args)
    )
    try:
        metrics = loop.tick()
        assert metrics["stale"] and metrics["checked_positions"] == 2
        assert delivered[0][1]["stale"]
    finally:
        loop.stop()


def test_source_position_and_consumer_errors_are_reported_and_next_cycle_survives():
    count = [0]

    def read():
        count[0] += 1
        if count[0] == 1:
            raise OSError("not echoed")
        return source(2)

    def check(p, c):
        if p["contract_id"] == 0:
            raise ValueError("not echoed")
        return {"ok": True}

    def consume(*_):
        raise RuntimeError("not echoed")

    loop = PositionCheckLoop(read, check, consume)
    try:
        first = loop.tick()
        assert first["snapshot_errors"] == 1 and first["callback_errors"] == 1
        assert first["stale"]
        second = loop.tick()
        assert second["completed_cycles"] == 2
        assert second["position_errors"] == 1 and second["callback_errors"] == 2
        assert "not echoed" not in str(second)
    finally:
        loop.stop()


def test_scheduler_keeps_cadence_and_stop_does_not_wait_for_slow_checks():
    times = []
    release = threading.Event()
    loop = PositionCheckLoop(
        lambda: source(1),
        lambda p, c: {"ok": True},
        lambda *_: times.append(time.monotonic()),
        interval_seconds=0.05,
    )
    try:
        assert loop.start()
        assert not loop.start()
        deadline = time.monotonic() + 3
        while len(times) < 4 and time.monotonic() < deadline:
            time.sleep(0.005)
        loop.stop()
        assert len(times) >= 4
        # CI runners can stall a tick; only guard against a collapsed or runaway cadence.
        assert all(0.02 <= b - a <= 0.5 for a, b in zip(times, times[1:], strict=False))

        slow = PositionCheckLoop(
            lambda: source(10),
            lambda p, c: release.wait(3) or {"ok": True},
            lambda *_: None,
            interval_seconds=0.1,
            workers=1,
        )
        try:
            slow.tick()
            started = time.monotonic()
            slow.stop()
            assert time.monotonic() - started < 1
            assert not slow.start()  # No replacement pool while the old job is still alive.
        finally:
            release.set()
            slow.stop()
    finally:
        release.set()
        loop.stop()
