# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Measure what a job on a Pool costs, as the other benches measure a task: bytes
per queued job, the rate jobs go from submit() to having run, the rate a
cancel() then a result() ends queued jobs, and the round-trip rate of one job
at a time, submit() then result().

The jobs do nothing, so what is measured is the pool's: a queued job is its
Job, its done Chan, its child token and its slot in the queue; a run is a
worker taking it off the queue, running it in a context of its own and ending
it. The workers are thread tasks.
"""

from __future__ import annotations

import contextlib
import threading
import time
import tracemalloc
from collections.abc import Callable
from typing import TypeVar

from ..core.runtime import Runtime
from ..errors import StoppedError
from ..pool import Job, Pool
from .measure import ThreadArrivals, bytes_per, check_count, held_children

T = TypeVar("T")

# The workers of the pool the rates are measured on
WORKERS = 4
# Seconds a measurement waits on the pool before it counts as stuck
DUE = 60.0


def _nothing() -> None:
    """A job that does nothing: what it costs is the pool's."""


def _held(arrivals: ThreadArrivals, release: threading.Event) -> None:
    """A job holding its worker: arrive, then wait for *release*."""
    arrivals.arrive()
    release.wait()


class _Hold:
    """Every worker of a pool held by a job of its own, until release()."""

    def __init__(self, pool: Pool, workers: int) -> None:
        """Hold the *workers* of *pool*: one held job each, all running by
        the time this returns. A hold that fails releases the workers it
        took: a held job waits on the hold's event, which a stop of the pool
        does not set.

        Raises:
            TimeoutError: If they are not all running within DUE seconds.
            And whatever submit() raises.
        """
        self._release = threading.Event()
        arrivals = ThreadArrivals(workers)
        try:
            self._jobs = [
                pool.submit(_held, arrivals, self._release) for _ in range(workers)
            ]
            if not arrivals.all.wait(timeout=DUE):
                raise TimeoutError(
                    f"{workers} held jobs did not all run in {DUE:.0f} s"
                )
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        """Let the workers go on to the jobs queued behind the held ones."""
        self._release.set()


def _on_pool(
    tasks: Runtime, workers: int, queue: int, measure: Callable[[Pool], T]
) -> T:
    """*measure*(pool), on a pool of *workers* on *tasks* with a queue of
    *queue*; the pool is closed and its workers ended after, or stopped if
    *measure* raised."""
    pool = Pool(tasks, workers=workers, queue=queue, name="appinfra-rt-bench-pool")
    try:
        result = measure(pool)
    except BaseException:
        pool.stop()
        pool.wait(timeout=DUE)
        raise
    pool.close()
    pool.wait(timeout=DUE)
    return result


def _queue(pool: Pool, count: int) -> list[Job]:
    """*count* jobs submitted to *pool*, whose workers are held: queued."""
    return [pool.submit(_nothing) for _ in range(count)]


def _drain(jobs: list[Job]) -> None:
    """Wait until each of *jobs* has ended."""
    for job in jobs:
        job.result(timeout=DUE)


def _queued_cost(pool: Pool, count: int) -> float:
    """Bytes per job of *count* queued on *pool*, one worker of it. Warmed
    first, as bytes_per_warmed() does: the queue grows in steps and never
    shrinks, so a run that grows it costs more than one that does not."""
    owned = not tracemalloc.is_tracing()
    if owned:
        tracemalloc.start()
    try:
        hold = _Hold(pool, 1)
        try:
            warm = _queue(pool, count)
        finally:
            hold.release()
        _drain(warm)
        del warm
        hold = _Hold(pool, 1)
        try:
            size, jobs = bytes_per(lambda: _queue(pool, count), count)
        finally:
            hold.release()
        _drain(jobs)
        return size
    finally:
        if owned:
            tracemalloc.stop()


def pool_cost(tasks: Runtime, count: int) -> float:
    """Bytes per queued job, over *count* do-nothing jobs submitted to a pool
    on *tasks* whose one worker is held: the Job, its done Chan, its child
    token and its slot in the queue.

    Raises:
        ValueError: If *count* is less than 1.
    """
    check_count(count)

    def cost(pool: Pool) -> float:
        # Each job's token is a child of the pool's
        with held_children(pool._token):
            return _queued_cost(pool, count)

    return _on_pool(tasks, 1, count, cost)


def _start_rate(pool: Pool, count: int) -> float:
    """Jobs per second, *count* of them, from submit() to *pool*, its
    workers free, until each has run."""
    began = time.perf_counter()
    _drain(_queue(pool, count))
    return count / (time.perf_counter() - began)


def _stop_rate(pool: Pool, count: int) -> float:
    """Jobs per second, *count* of them queued behind the held workers of
    *pool*, that a cancel() of each, then a result() of each, ends: the
    workers, released, end each cancelled job without running it."""
    hold = _Hold(pool, WORKERS)
    try:
        jobs = _queue(pool, count)
    except BaseException:
        hold.release()
        raise
    began = time.perf_counter()
    try:
        for job in jobs:
            job.cancel()
    finally:
        # After the cancels: the workers, released, end each job unrun
        hold.release()
    for job in jobs:
        with contextlib.suppress(StoppedError):  # its cancel ended it: no result
            job.result(timeout=DUE)
    return count / (time.perf_counter() - began)


def pool_rates(tasks: Runtime, count: int) -> tuple[float, float]:
    """Jobs per second from submit() until each has run, over *count*
    do-nothing jobs on a pool of WORKERS on *tasks*; and jobs per second
    that a cancel() of each, then a result() of each, ends, over *count*
    queued behind the held workers: a task's start and stop, for a job.

    Raises:
        ValueError: If *count* is less than 1.
    """
    check_count(count)

    def rates(pool: Pool) -> tuple[float, float]:
        return _start_rate(pool, count), _stop_rate(pool, count)

    return _on_pool(tasks, WORKERS, count, rates)


def _round_trips(pool: Pool, count: int) -> float:
    """*count* jobs on *pool*, each submitted once the one before has
    ended; returns how many per second."""
    began = time.perf_counter()
    for _ in range(count):
        pool.submit(_nothing).result(timeout=DUE)
    return count / (time.perf_counter() - began)


def pool_round_trip_rate(tasks: Runtime, count: int) -> float:
    """Jobs per second, *count* of them, each submitted to a pool of one
    worker on *tasks* and its result() taken before the next: a job's round
    trip, next to a Chan's.

    Raises:
        ValueError: If *count* is less than 1.
    """
    check_count(count)
    return _on_pool(tasks, 1, 0, lambda pool: _round_trips(pool, count))
