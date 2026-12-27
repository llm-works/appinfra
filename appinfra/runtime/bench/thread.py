# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Measure what a task on a thread of its own costs: bytes per parked task (a
plain thread's part and the runtime's, stacks not counted), the rate tasks
spawn and end, and the round-trip rate over channels between two tasks.
"""

from __future__ import annotations

import functools
import threading
import time
from dataclasses import dataclass

from ...log import Logger
from ..chan import Chan
from ..config import Config
from ..core.runtime import Runtime
from ..core.task import Target, Task, this_task
from .measure import (
    Latencies,
    TaskCost,
    ThreadArrivals,
    check_count,
    in_empty_context,
    spawn_and_cancel_rates,
    spawn_and_stop_rates,
    spawn_parked,
    start_latencies,
    start_stamp,
    task_cost,
)


def _parked(arrivals: ThreadArrivals, event: threading.Event) -> None:
    """Arrive, then park on the shared *event*: for memory measurements."""
    arrivals.arrive()
    event.wait()


def _parked_alone(arrivals: ThreadArrivals) -> None:
    """Arrive, then park until the task is stopped: for rate measurements."""
    arrivals.arrive()
    this_task().stop.wait()


@dataclass(frozen=True)
class _Parked:
    """The threads or tasks of one run, and the event they park on."""

    event: threading.Event
    plain: list[threading.Thread]
    spawned: list[Task]


def _arrived(arrivals: ThreadArrivals, count: int, what: str) -> None:
    """Wait until *count* of *what* have arrived; TimeoutError after 60 s."""
    if not arrivals.all.wait(timeout=60.0):
        raise TimeoutError(f"{count:,} {what} did not all start in 60 s")


def _start_plain(count: int) -> _Parked:
    """Start *count* plain threads, all parked; released if not all start."""
    arrivals, event = ThreadArrivals(count), threading.Event()
    plain = [
        threading.Thread(
            target=_parked,
            args=(arrivals, event),
            name="appinfra-rt-bench-park",
            daemon=True,
        )
        for _ in range(count)
    ]
    try:
        for thread in plain:
            thread.start()
        _arrived(arrivals, count, "threads")
    except BaseException:
        event.set()
        raise
    return _Parked(event, plain, [])


def _start_tasks(tasks: Runtime, count: int) -> _Parked:
    """Spawn *count* thread tasks on *tasks*, all parked; released if not all start."""
    arrivals, event = ThreadArrivals(count), threading.Event()
    try:
        spawned = in_empty_context(
            lambda: [tasks.spawn(_parked, arrivals, event) for _ in range(count)]
        )
        _arrived(arrivals, count, "thread tasks")
    except BaseException:
        event.set()
        raise
    return _Parked(event, [], spawned)


def _end(parked: _Parked) -> None:
    """Release the threads or tasks of *parked* and wait until each has ended."""
    parked.event.set()
    for thread in parked.plain:
        thread.join(timeout=60.0)
    for task in parked.spawned:
        task.wait(timeout=60.0)


def _spawn_parked(tasks: Runtime, count: int) -> tuple[list[Task], float]:
    """Spawn *count* thread tasks parked until stopped on *tasks*; returns them,
    and how many per second were spawned and running."""
    arrivals = ThreadArrivals(count)
    began = time.perf_counter()
    spawned = spawn_parked(
        lambda: tasks.spawn(_parked_alone, arrivals),
        count,
        lambda: _arrived(arrivals, count, "thread tasks"),
    )
    return spawned, count / (time.perf_counter() - began)


def thread_cost(tasks: Runtime, count: int) -> TaskCost:
    """Bytes per parked thread task on *tasks*, over *count* threads run as
    plain threads and as runtime tasks, in rounds."""
    return task_cost(
        functools.partial(_start_plain, count),
        functools.partial(_start_tasks, tasks, count),
        _end,
        count,
    )


def thread_rates(tasks: Runtime, count: int) -> tuple[float, float]:
    """Thread tasks per second spawned and running, over *count* parked on
    *tasks*, and tasks per second ended by a cancel() of each."""
    return spawn_and_cancel_rates(tasks, count, _spawn_parked)


def thread_latencies(tasks: Runtime, count: int) -> Latencies:
    """Start latencies of *count* thread tasks spawned one at a time on
    *tasks*."""
    return start_latencies(lambda: tasks.spawn(start_stamp, target=Target.LOCAL), count)


def thread_runtime_rates(lg: Logger, config: Config, count: int) -> tuple[float, float]:
    """Thread tasks per second spawned and running, over *count* parked on a
    runtime of its own, and tasks per second its one cancel().join() then ends."""
    return spawn_and_stop_rates(lg, config, count, _spawn_parked, timeout=60.0)


def doubler(inbox: Chan[int], outbox: Chan[int]) -> None:
    """Answer each value on *inbox* with it doubled, until *inbox* is closed."""
    for value in inbox:
        outbox.send(value * 2, timeout=60.0)


def round_trips(inbox: Chan[int], outbox: Chan[int], count: int) -> float:
    """*count* round trips to a doubler, sync; returns how many per second."""
    began = time.perf_counter()
    for i in range(count):
        inbox.send(i, timeout=60.0)
        outbox.recv(timeout=60.0)
    return count / (time.perf_counter() - began)


def thread_round_trip_rate(tasks: Runtime, count: int) -> float:
    """Round trips per second, *count* of them, from a thread task on *tasks* to
    a doubler thread task and back, over two channels."""
    check_count(count)
    inbox, outbox = Chan[int](1), Chan[int](1)
    doubling = tasks.spawn(doubler, inbox, outbox)
    try:
        rate: float = tasks.spawn(round_trips, inbox, outbox, count).wait(timeout=300.0)
        return rate
    finally:
        inbox.close()
        doubling.wait(timeout=60.0)
