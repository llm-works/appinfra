# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a task's cost is made of over rounds of measurements: one-off
allocations that land in one round, as a table growing, are left out."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from appinfra.runtime.bench import measure
from appinfra.runtime.bench.measure import (
    Latencies,
    least_cost,
    start_latencies,
    task_cost,
)


def series(values: Iterable[float]) -> Callable[[], float]:
    """A measurement giving *values* in turn."""
    return iter(values).__next__


def test_a_one_off_allocation_in_the_net_round_is_left_out() -> None:
    cost = least_cost(series([1085] * 5), series([1965, 2096, 1965, 1966, 1965]), 5)
    assert (cost.base, cost.runtime) == (1085, 880)


def test_a_one_off_allocation_in_the_plain_round_is_left_out() -> None:
    # Charged to the plain tasks, it would take as much from the runtime's
    cost = least_cost(series([1118, 1085, 1085]), series([1965] * 3), 3)
    assert (cost.base, cost.runtime) == (1085, 880)


def test_plain_and_net_are_measured_in_turn() -> None:
    order: list[str] = []

    def measure(side: str) -> Callable[[], float]:
        return lambda: order.append(side) or 1.0

    least_cost(measure("plain"), measure("net"), 2)
    assert order == ["plain", "net", "plain", "net"]


def test_a_count_below_one_is_refused_before_anything_runs() -> None:
    started: list[str] = []
    with pytest.raises(ValueError, match="count must be at least 1"):
        task_cost(lambda: started.append("plain"), lambda: None, lambda _: None, 0)
    assert started == []


def test_latencies_are_the_median_the_99th_percentile_and_the_longest() -> None:
    latencies = Latencies.of([float(n) for n in reversed(range(1, 201))])
    assert (latencies.p50, latencies.p99, latencies.max) == (100.0, 198.0, 200.0)


def test_one_latency_is_each_of_them() -> None:
    assert Latencies.of([7.0]) == Latencies(p50=7.0, p99=7.0, max=7.0)


def test_a_start_latency_ends_at_the_start_the_task_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Spawned at 10.0, started at 10.5, its end seen at 12.0
    monkeypatch.setattr(
        measure, "time", SimpleNamespace(perf_counter=series([10.0, 12.0]))
    )
    task = MagicMock()
    task.wait.return_value = 10.5
    assert start_latencies(lambda: task, 1) == Latencies(p50=0.5, p99=0.5, max=0.5)
