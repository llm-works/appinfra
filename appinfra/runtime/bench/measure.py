# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the benches of each task kind measure with: arrivals of started tasks,
bytes allocated per item, and the rates tasks spawn and end at."""

from __future__ import annotations

import contextvars
import dataclasses
import gc
import math
import threading
import time
import tracemalloc
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from ...log import Logger
from ..config import Config
from ..core.runtime import Runtime
from ..core.task import Target, Task
from ..errors import StoppedError

T = TypeVar("T")

# Rounds a task's cost is measured in: an allocation made once, as a table
# growing, lands in one round's measurement and not in the others
COST_ROUNDS = 3

# Spawns *count* tasks of one kind on a runtime, each parked until it is stopped;
# returns them, and how many per second were spawned and running
SpawnParked = Callable[[Runtime, int], tuple[list[Task], float]]


@dataclass(frozen=True)
class TaskCost:
    """Bytes per parked task: what the same work costs without the runtime (a
    plain asyncio task, or a plain thread), and what the runtime adds."""

    base: float
    runtime: float

    @property
    def net(self) -> float:
        """What a parked task costs on the runtime, before what it holds."""
        return self.base + self.runtime


@dataclass(frozen=True)
class Latencies:
    """Seconds from a spawn() to the start_stamp() its task reports: the
    median, the 99th percentile and the longest of the spawns measured."""

    p50: float
    p99: float
    max: float

    @classmethod
    def of(cls, samples: Sequence[float]) -> Latencies:
        """The latencies of *samples*, one or more."""
        ordered = sorted(samples)
        check_count(len(ordered))

        def at(share: float) -> float:
            return ordered[max(0, math.ceil(share * len(ordered)) - 1)]

        return cls(p50=at(0.5), p99=at(0.99), max=ordered[-1])


def start_stamp() -> float:
    """time.perf_counter(): a task's first instruction, as its result. On a
    clock every process of the machine shares."""
    return time.perf_counter()


async def astart_stamp() -> float:
    """start_stamp(), as a coroutine: for a task on the event loop."""
    return time.perf_counter()


def start_latencies(spawn: Callable[[], Task], count: int) -> Latencies:
    """The latencies of *count* spawns, one at a time, each once the one
    before has ended: *spawn* spawns a task whose result is start_stamp()
    as it began, such as start_stamp() or astart_stamp() itself."""
    check_count(count)
    samples = []
    for _ in range(count):
        began = time.perf_counter()
        task = spawn()
        samples.append(task.wait(timeout=60.0) - began)
    return Latencies.of(samples)


def check_count(count: int) -> None:
    """Raise ValueError if *count* is less than 1."""
    if count < 1:
        raise ValueError(f"count must be at least 1, got {count}")


def in_empty_context(spawn: Callable[[], T]) -> T:
    """Call *spawn* in an empty contextvars context."""
    # A task copies the spawner's context and sets its own variable in the copy:
    # the copy's nodes, and so the bytes, depend on where the variables already
    # in it hash, randomized per process. Empty, every process measures the same
    return contextvars.Context().run(spawn)


class Arrivals:
    """Counts coroutines that have started; ``all`` is set once all *expected*
    have. Not thread-safe: arrive() is called on the loop thread only."""

    def __init__(self, expected: int) -> None:
        """Wait for *expected* arrivals, 1 or more."""
        check_count(expected)
        self._left = expected
        self.all = threading.Event()

    def arrive(self) -> None:
        """Count one as started."""
        self._left -= 1
        if self._left == 0:
            self.all.set()


class ThreadArrivals(Arrivals):
    """Arrivals counted from any thread."""

    def __init__(self, expected: int) -> None:
        """Wait for *expected* arrivals, 1 or more."""
        super().__init__(expected)
        self._lock = threading.Lock()

    def arrive(self) -> None:
        """Count one as started."""
        with self._lock:
            super().arrive()


def cancel_all(spawned: Sequence[Task]) -> None:
    """Cancel every task of *spawned*, then wait until each has ended; the
    first error other than StoppedError is raised once all have."""
    for task in spawned:
        task.cancel()
    first: BaseException | None = None
    for task in spawned:
        try:
            task.wait(timeout=60.0)
        except StoppedError:  # Its stop ended it: no result
            pass
        except BaseException as e:
            first = first or e
    if first is not None:
        raise first


def spawn_parked(
    spawn: Callable[[], Task], count: int, arrived: Callable[[], None]
) -> list[Task]:
    """*count* tasks from *spawn*, each parked once *arrived* returns; on an
    error the tasks already spawned are cancelled and ended first."""
    check_count(count)
    spawned: list[Task] = []
    try:
        # One at a time: a spawn that raises leaves the earlier ones listed
        for _ in range(count):
            spawned.append(spawn())  # noqa: PERF401
        arrived()
    except BaseException:
        cancel_all(spawned)
        raise
    return spawned


def spawn_and_cancel_rates(
    tasks: Runtime, count: int, spawn_parked: SpawnParked
) -> tuple[float, float]:
    """Tasks per second spawned and running, over *count* that *spawn_parked*
    parks on *tasks*, and tasks per second that cancel_all() ends."""
    spawned, spawn = spawn_parked(tasks, count)
    began = time.perf_counter()
    cancel_all(spawned)
    return spawn, count / (time.perf_counter() - began)


def spawn_and_stop_rates(
    lg: Logger, config: Config, count: int, spawn_parked: SpawnParked, timeout: float
) -> tuple[float, float]:
    """Tasks per second spawned and running, over *count* that *spawn_parked*
    parks on a runtime of its own, of *config*, and tasks per second its one
    cancel(*timeout*).join() then ends."""
    # LOCAL whatever *config* says: the tasks measured run in this process
    local = dataclasses.replace(config, default_target=Target.LOCAL)
    with Runtime(lg, local) as rt:
        _, spawn = spawn_parked(rt, count)
        began = time.perf_counter()
        rt.cancel(timeout).join()
        stop = count / (time.perf_counter() - began)
    return spawn, stop


def bytes_per(start: Callable[[], T], count: int) -> tuple[float, T]:
    """Bytes per item that *start* keeps allocated, starting *count* of them, and
    what *start* returned."""
    check_count(count)
    gc.collect()
    # A session the caller started stays theirs: stopping it would discard its traces
    owned = not tracemalloc.is_tracing()
    if owned:
        tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        started = start()
        # A full collection also empties CPython's free lists: what start() freed
        # onto them is still allocated to tracemalloc, by however much the gc left
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        if owned:
            tracemalloc.stop()
    size = sum(d.size_diff for d in after.compare_to(before, "filename"))
    return size / count, started


def least_cost(
    plain: Callable[[], float], net: Callable[[], float], rounds: int
) -> TaskCost:
    """The cost of a task from *rounds* measurements of the bytes per plain
    task and per runtime task, taken in turn: the least of each, as an
    allocation made once only adds to the round it lands in."""
    check_count(rounds)
    plains, nets = [], []
    for _ in range(rounds):
        plains.append(plain())
        nets.append(net())
    base = min(plains)
    return TaskCost(base=base, runtime=min(nets) - base)


def task_cost(
    plain: Callable[[], T], net: Callable[[], T], end: Callable[[T], object], count: int
) -> TaskCost:
    """least_cost() of COST_ROUNDS rounds of bytes per task, *plain* and *net*
    each starting *count*, ended by *end*: in one tracing session, after one
    unmeasured run of each, which keeps container growth out."""
    check_count(count)
    owned = not tracemalloc.is_tracing()
    if owned:
        tracemalloc.start()
    try:
        end(plain())
        end(net())
        return least_cost(
            lambda: _bytes_ended(plain, end, count),
            lambda: _bytes_ended(net, end, count),
            COST_ROUNDS,
        )
    finally:
        if owned:
            tracemalloc.stop()


def _bytes_ended(
    start: Callable[[], T], end: Callable[[T], object], count: int
) -> float:
    """bytes_per() of *start*; what it started is then ended by *end*."""
    cost, started = bytes_per(start, count)
    end(started)
    return cost
