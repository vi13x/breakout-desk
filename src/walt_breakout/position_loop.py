"""Bounded local position checks independent of slow exchange I/O.

Callbacks must not perform network/SQLite work. The consumer of ``on_cycle``
queues any action and revalidates its identity and current state before writing.
"""

from __future__ import annotations

import copy
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait


def _millis():
    return time.time_ns() // 1_000_000


class PositionCheckLoop:
    def __init__(
        self,
        snapshot_callback,
        check_position_callback,
        on_cycle_callback,
        *,
        interval_seconds=1,
        workers=4,
        max_snapshot_age_ms=5000,
    ):
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive and finite")
        if type(workers) is not int or not 1 <= workers <= 4:
            raise ValueError("workers must be an integer in 1..4")
        if type(max_snapshot_age_ms) is not int or max_snapshot_age_ms <= 0:
            raise ValueError("max_snapshot_age_ms must be positive")
        self._source = snapshot_callback
        self._check = check_position_callback
        self._consume = on_cycle_callback
        self.interval_seconds = float(interval_seconds)
        self.workers = workers
        self.max_snapshot_age_ms = max_snapshot_age_ms
        self._lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._executor = None
        self._batch = None
        self._retired = []
        self._closed = False
        self._metrics = {
            "running": False,
            "interval_seconds": self.interval_seconds,
            "workers": workers,
            "tick_count": 0,
            "cycles": 0,
            "completed_cycles": 0,
            "checked_positions": 0,
            "total_positions": 0,
            "snapshot_age_ms": None,
            "stale": True,
            "elapsed_ms": 0.0,
            "started_ms": None,
            "completed_ms": None,
            "overruns": 0,
            "skipped_ticks": 0,
            "callback_errors": 0,
            "position_errors": 0,
            "snapshot_errors": 0,
            "scheduler_overruns": 0,
            "pending": False,
            "last_error": "",
        }

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self._metrics)

    def _age(self, context):
        stamp = context.get("account", {}).get("updated_ms")
        age = _millis() - stamp if type(stamp) in (int, float) and math.isfinite(stamp) else None
        stale = age is None or age < 0 or age > self.max_snapshot_age_ms
        return age, stale

    def _job(self, position, context):
        try:
            result = self._check(copy.deepcopy(position), copy.deepcopy(context))
            if not isinstance(result, dict):
                raise TypeError("position check must return a dictionary")
            return copy.deepcopy(result)
        except Exception as exc:
            return {
                "contract_id": position.get("contract_id"),
                "ok": False,
                "error": type(exc).__name__,
            }

    def _finish(self, batch):
        results = []
        for future in batch["futures"]:
            try:
                results.append(future.result())
            except BaseException as exc:
                results.append({"ok": False, "error": type(exc).__name__})
        with self._lock:
            if self._closed or self._batch is not batch:
                return self.snapshot()
            age, stale = self._age(batch["context"])
            self._metrics.update(
                completed_cycles=self._metrics["completed_cycles"] + 1,
                checked_positions=len(results),
                completed_ms=_millis(),
                elapsed_ms=(time.perf_counter() - batch["started"]) * 1000,
                snapshot_age_ms=age,
                stale=stale,
                pending=False,
                position_errors=sum(bool(r.get("error")) for r in results),
            )
            self._batch = None
            metrics = self.snapshot()
        if not self._stop.is_set():
            try:
                self._consume(copy.deepcopy(results), metrics, copy.deepcopy(batch["context"]))
            except Exception as exc:
                with self._lock:
                    self._metrics["callback_errors"] += 1
                    self._metrics["last_error"] = "on_cycle: " + type(exc).__name__
        return self.snapshot()

    def tick(self):
        """Start one batch, or collect one retained batch; never accumulate work."""
        if not self._tick_lock.acquire(blocking=False):
            with self._lock:
                self._metrics["skipped_ticks"] += 1
            return self.snapshot()
        try:
            started = time.perf_counter()
            with self._lock:
                if self._closed:
                    return self.snapshot()
                self._metrics["tick_count"] += 1
                previous = self._batch
            if previous is not None:
                if all(f.done() for f in previous["futures"]):
                    return self._finish(previous)
                with self._lock:
                    self._metrics["skipped_ticks"] += 1
                    self._metrics["elapsed_ms"] = (time.perf_counter() - previous["started"]) * 1000
                    age, stale = self._age(previous["context"])
                    self._metrics.update(snapshot_age_ms=age, stale=stale)
                return self.snapshot()

            error = ""
            try:
                context = copy.deepcopy(self._source())
                if not isinstance(context, dict) or not isinstance(context.get("account"), dict):
                    raise TypeError("missing account snapshot")
                positions = context["account"].get("positions")
                if not isinstance(positions, list | tuple) or not all(
                    isinstance(p, dict) for p in positions
                ):
                    raise TypeError("invalid positions snapshot")
            except Exception as exc:
                context = {"account": {"positions": [], "updated_ms": None}}
                positions = []
                error = "snapshot: " + type(exc).__name__
            age, stale = self._age(context)
            with self._lock:
                if self._closed:
                    return self.snapshot()
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=self.workers, thread_name_prefix="position-check"
                    )
                futures = [self._executor.submit(self._job, p, context) for p in positions]
                batch = {"context": context, "futures": futures, "started": started}
                self._batch = batch
                self._metrics.update(
                    cycles=self._metrics["cycles"] + 1,
                    checked_positions=0,
                    total_positions=len(positions),
                    started_ms=_millis(),
                    completed_ms=None,
                    snapshot_age_ms=age,
                    stale=stale,
                    elapsed_ms=0.0,
                    pending=True,
                    last_error=error,
                    snapshot_errors=self._metrics["snapshot_errors"] + bool(error),
                    position_errors=0,
                )
            budget = max(0, min(0.8, self.interval_seconds * 0.8) - (time.perf_counter() - started))
            _, unfinished = wait(futures, timeout=budget)
            if not unfinished:
                return self._finish(batch)
            with self._lock:
                self._metrics["overruns"] += 1
                self._metrics["elapsed_ms"] = (time.perf_counter() - started) * 1000
            return self.snapshot()
        finally:
            self._tick_lock.release()

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self._retired = [f for f in self._retired if not f.done()]
            if self._retired:
                self._metrics["last_error"] = "previous batch is still stopping"
                return False
            self._closed = False
            self._stop.clear()
            self._metrics["running"] = True

            def run():
                deadline = time.perf_counter()
                while not self._stop.is_set():
                    try:
                        self.tick()
                    except Exception as exc:
                        with self._lock:
                            self._metrics["callback_errors"] += 1
                            self._metrics["last_error"] = "scheduler: " + type(exc).__name__
                    deadline += self.interval_seconds
                    current = time.perf_counter()
                    if deadline < current:
                        with self._lock:
                            self._metrics["scheduler_overruns"] += 1
                        deadline = current + self.interval_seconds
                    self._stop.wait(max(0, deadline - current))
                with self._lock:
                    self._metrics["running"] = False

            self._thread = threading.Thread(target=run, daemon=True, name="position-clock")
            self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        with self._lock:
            self._closed = True
            if self._batch is not None:
                self._retired.extend(self._batch["futures"])
                for future in self._batch["futures"]:
                    future.cancel()
                self._batch = None
            self._metrics.update(running=False, pending=False)
            executor, self._executor = self._executor, None
            thread = self._thread
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.9)
        return self.snapshot()
