# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The pool bench's measurements, on a few jobs: each returns its number and
ends its pool, workers included, before it returns."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Job, Pool, Runtime
from appinfra.runtime.bench import pool as bench_pool
from appinfra.runtime.bench import pool_cost, pool_rates, pool_round_trip_rate

COUNT = 8
# Seconds the runtime may take to stop: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with its loop thread running: a pool's group runs a task
    on the loop, and a loop thread first started by a measurement would
    count as left behind by it."""
    rt = Runtime(MagicMock())
    rt.start()
    rt.spawn(asyncio.sleep, 0).wait(DUE)
    yield rt
    rt.stop(timeout=DUE)


def _ends_its_workers(rt: Runtime, measure: Callable[[], object]) -> object:
    """*measure*(), checked to leave no worker thread behind: the pool's
    wait() has joined them before it returns. Only threads it started
    count: one alive before, another test's, may end meanwhile."""
    before = set(threading.enumerate())
    result = measure()
    assert set(threading.enumerate()) - before == set()
    return result


class TestEndsItsWorkers:
    def test_a_thread_ending_meanwhile_is_not_left_behind(self, rt: Runtime) -> None:
        """A thread started before the measurement, another test's say, may
        end while it runs: that thread is not one the measurement left."""
        go = threading.Event()
        other = threading.Thread(target=go.wait, args=(DUE,))
        other.start()

        def measure() -> int:
            go.set()
            other.join(DUE)
            return 1

        assert _ends_its_workers(rt, measure) == 1


class TestPoolBench:
    def test_cost_is_bytes_per_queued_job(self, rt: Runtime) -> None:
        size = _ends_its_workers(rt, lambda: pool_cost(rt, COUNT))
        assert isinstance(size, float)
        assert size > 0

    def test_start_and_stop_rates(self, rt: Runtime) -> None:
        """Jobs run from submit(), and jobs ended by a cancel() of each."""
        rates = _ends_its_workers(rt, lambda: pool_rates(rt, COUNT))
        start, stop = rates  # type: ignore[misc]
        assert start > 0
        assert stop > 0

    def test_round_trip_rate(self, rt: Runtime) -> None:
        trips = _ends_its_workers(rt, lambda: pool_round_trip_rate(rt, COUNT))
        assert isinstance(trips, float)
        assert trips > 0

    @pytest.mark.parametrize("measure", [pool_cost, pool_rates, pool_round_trip_rate])
    def test_a_count_below_1_is_refused(
        self, rt: Runtime, measure: Callable[[Runtime, int], object]
    ) -> None:
        with pytest.raises(ValueError, match="count must be at least 1"):
            measure(rt, 0)


def _failing_once_held(
    pool: Pool, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    """Make the *failing*-th submit() to *pool* raise, once a held job runs:
    a worker is held by then. The others submit."""
    held = threading.Event()
    real_held = bench_pool._held

    def marked(*args: object) -> None:
        held.set()
        real_held(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(bench_pool, "_held", marked)
    submit, calls = pool.submit, 0

    def counted(fn: Callable[..., object], *args: object) -> Job:
        nonlocal calls
        calls += 1
        if calls == failing:
            assert held.wait(DUE)
            raise RuntimeError("submit failed")
        return submit(fn, *args)

    pool.submit = counted  # type: ignore[method-assign]


class TestHoldFailing:
    def test_a_hold_failing_partway_releases_the_workers_it_took(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A held job waits on the hold's event, which a pool's stop does not
        set: the hold sets it when it fails, or the worker stays held and the
        pool's wait runs out."""
        pool = Pool(rt, workers=2, queue=2)
        _failing_once_held(pool, monkeypatch, 2)
        with pytest.raises(RuntimeError, match="submit failed"):
            bench_pool._Hold(pool, 2)
        pool.stop()
        pool.wait(timeout=DUE)  # the failure path is its TimeoutError

    def test_a_warm_up_failing_releases_its_hold(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The second submit() is the warm-up's first job, behind the hold."""
        pool = Pool(rt, workers=1, queue=COUNT)
        _failing_once_held(pool, monkeypatch, 2)
        with pytest.raises(RuntimeError, match="submit failed"):
            bench_pool._queued_cost(pool, COUNT)
        pool.stop()
        pool.wait(timeout=DUE)

    def test_a_cancel_failing_releases_its_hold(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing(job: Job) -> None:
            raise RuntimeError("cancel failed")

        pool = Pool(rt, workers=bench_pool.WORKERS, queue=COUNT)
        monkeypatch.setattr(Job, "cancel", failing)
        with pytest.raises(RuntimeError, match="cancel failed"):
            bench_pool._stop_rate(pool, COUNT)
        monkeypatch.undo()
        pool.stop()
        pool.wait(timeout=DUE)
