# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Scheduler benchmark: what the scheduling process carries. Each job goes
through it twice, out and back; each record a worker logs is handled there.
Two workers by default, as a regression check that fits ``make check``;
``APPINFRA_RUNTIME_BENCH=full`` runs eight. Run with ``make test.perf.v`` to
see the numbers.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

from appinfra.log import Logger, LoggingBuilder
from appinfra.runtime import Factory, Pool, Scheduler, SchedulerPolicy, this_task
from tests.helpers.perf import RATE_SHARE, rates_over

FULL = os.environ.get("APPINFRA_RUNTIME_BENCH") == "full"
WORKERS = 8 if FULL else 2
JOBS = 20_000 if FULL else 2_000
RECORDS = 20_000 if FULL else 5_000

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 60.0


class Sink:
    """A stream that counts the lines the handlers write."""

    def __init__(self) -> None:
        self.lines = 0

    def write(self, s: str) -> int:
        self.lines += s.count("\n")
        return len(s)

    def flush(self) -> None: ...


def identity(n: int) -> int:
    return n


def chatty(records: int) -> int:
    """Log *records* records from a worker."""
    lg = this_task().lg
    for i in range(records):
        lg.info("record", extra={"i": i})
    return records


def until(predicate: Callable[[], bool]) -> None:
    """Poll *predicate* until true; the deadline is the failure path. The
    workers' start signals nothing outside the scheduler."""
    deadline = threading.Event()
    timer = threading.Timer(DUE, deadline.set)
    timer.start()
    try:
        while not predicate():
            assert not deadline.wait(0.01), "the workers never got ready"
    finally:
        timer.cancel()


def ready(sched: Scheduler) -> None:
    until(lambda: sum(w.ready for w in sched.load().workers) == WORKERS)


def policy() -> SchedulerPolicy:
    return SchedulerPolicy(max_workers=WORKERS, min_workers=WORKERS)


def job_rate(lg: Logger) -> float:
    """Jobs out to the workers and back, per second, all spawned at once."""
    with Factory(lg).create() as rt:
        sched = Scheduler(rt, policy())
        ready(sched)
        pool = Pool(sched, WORKERS)  # a slot per worker: a full scheduler refuses
        start = time.monotonic()
        tasks = [pool.spawn(identity, i) for i in range(JOBS)]
        for t in tasks:
            t.wait(DUE)
        return JOBS / (time.monotonic() - start)


def log_rate(lg: Logger, sink: Sink) -> float:
    """Records the workers log, handled in the scheduling process, per
    second; the runtime's stop waits for the last of them."""
    with Factory(lg).create() as rt:
        sched = Scheduler(rt, policy())
        ready(sched)
        before = sink.lines
        start = time.monotonic()
        tasks = [sched.spawn(chatty, RECORDS) for _ in range(WORKERS)]
        for t in tasks:
            t.wait(DUE)
        rt.shutdown(timeout=DUE)
        handled = sink.lines - before
        assert handled >= WORKERS * RECORDS
        return handled / (time.monotonic() - start)


class TestScheduler:
    def test_job_rate(self) -> None:
        lg = LoggingBuilder("bench").with_level("warning").build()
        floor = 500 * RATE_SHARE
        (rate,) = rates_over(floor, lambda: (job_rate(lg),))

        print(f"\njobs: {rate:,.0f}/s ({JOBS:,}, {WORKERS} workers)")
        assert rate > floor, f"jobs: {rate:,.0f}/s"

    def test_log_rate_at_the_scheduling_process(self) -> None:
        sink = Sink()
        lg = (
            LoggingBuilder("bench")
            .with_level("info")
            .with_console_handler(stream=sink)
            .build()
        )
        floor = 10_000 * RATE_SHARE
        (rate,) = rates_over(floor, lambda: (log_rate(lg, sink),))

        print(f"\nlogs: {rate:,.0f} records/s ({WORKERS} workers x {RECORDS:,})")
        assert rate > floor, f"logs: {rate:,.0f} records/s"
