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

from appinfra.runtime import Runtime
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
    wait() has joined them before it returns."""
    before = threading.active_count()
    result = measure()
    assert threading.active_count() == before
    return result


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
