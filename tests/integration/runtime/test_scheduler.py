# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: jobs run in worker processes, placed and scaled by a Policy;
each job's Task is waited for and cancelled here as any."""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerLane,
    SchedulerLoad,
    SchedulerPolicy,
    StoppedError,
    TaskDone,
    this_task,
)

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker, which a
    mock cannot be."""
    runtime = Runtime(LoggerFactory.create_root(LogConfig.from_params(level="warning")))
    runtime.start()
    yield runtime
    runtime.stop(timeout=DUE)


def scheduler(rt: Runtime, **kwargs: Any) -> Scheduler:
    return Scheduler(rt, SchedulerPolicy(**kwargs))


# -- jobs: module level, so a worker imports them -----------------------------


def pid() -> int:
    return os.getpid()


async def apid() -> int:
    return os.getpid()


def held(report: Chan[int], gate: Chan[None]) -> int:
    """Report this worker's pid, then wait for the gate to close."""
    report.send(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        gate.recv(timeout=DUE)
    return os.getpid()


async def aheld(report: Chan[int], gate: Chan[None]) -> int:
    await report.asend(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        await gate.arecv(timeout=DUE)
    return os.getpid()


def until_stopped(report: Chan[int]) -> bool:
    report.send(os.getpid(), timeout=DUE)
    return this_task().token.wait(DUE)


def fails() -> None:
    raise ValueError("boom")


def dies() -> None:
    os._exit(3)


def identity(value: Any) -> Any:
    return value


def drain(report: Chan[int], count: int) -> list[int]:
    return [report.recv(timeout=DUE) for _ in range(count)]


def until(predicate: Callable[[], bool]) -> None:
    """Poll *predicate* until true; the deadline is the failure path. For a
    state change in the scheduler, which signals nothing outside it."""
    deadline = threading.Event()
    timer = threading.Timer(DUE, deadline.set)
    timer.start()
    try:
        while not predicate():
            assert not deadline.wait(0.01), "the condition never held"
    finally:
        timer.cancel()


class TestPlacement:
    def test_a_job_runs_in_a_worker_not_here(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert sched.spawn(apid).wait(DUE) != os.getpid()

    def test_sync_jobs_take_one_worker_each(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=3)
        report: Chan[int] = Chan(None, process=True)
        gate: Chan[None] = Chan(0, process=True)
        tasks = [sched.spawn(held, report, gate) for _ in range(3)]
        assert len(set(drain(report, 3))) == 3
        gate.close()
        assert len({t.wait(DUE) for t in tasks}) == 3

    def test_async_jobs_share_a_worker(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=3)
        report: Chan[int] = Chan(None, process=True)
        gate: Chan[None] = Chan(0, process=True)
        tasks = [sched.spawn(aheld, report, gate) for _ in range(5)]
        assert len(set(drain(report, 5))) == 1
        gate.close()
        for t in tasks:
            t.wait(DUE)

    def test_a_job_waits_while_every_worker_is_full(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None, process=True)
        gate: Chan[None] = Chan(0, process=True)
        first = sched.spawn(held, report, gate)
        drain(report, 1)
        second = sched.spawn(pid)
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 1)
        gate.close()
        assert second.wait(DUE) == first.wait(DUE)


class TestScaling:
    def test_min_workers_start_with_the_scheduler(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=4, min_workers=2)
        until(lambda: sum(w.ready for w in sched.load().workers) == 2)

    def test_idle_workers_beyond_the_minimum_retire(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=3, idle_timeout=0.0)
        report: Chan[int] = Chan(None, process=True)
        gate: Chan[None] = Chan(0, process=True)
        tasks = [sched.spawn(held, report, gate) for _ in range(3)]
        drain(report, 3)
        gate.close()
        for t in tasks:
            t.wait(DUE)
        until(lambda: len(sched.load().workers) == 1)
        assert sched.spawn(pid).wait(DUE) > 0


class TestEnds:
    def test_a_job_error_comes_back_with_the_worker_traceback(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(ValueError, match="boom") as info:
            sched.spawn(fails).wait(DUE)
        assert any("in the worker" in note for note in info.value.__notes__)

    def test_a_job_sends_its_end_on_done(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        done: Chan[TaskDone] = Chan(1)
        t = sched.spawn(identity, 7, name="seven", done=done)
        end = done.recv(timeout=DUE)
        assert (end.task_id, end.name, end.result, end.error) == (
            t.id,
            "seven",
            7,
            None,
        )

    def test_a_dead_worker_fails_its_job_and_another_starts(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(ProcessExitError):
            sched.spawn(dies).wait(DUE)
        assert sched.spawn(pid).wait(DUE) > 0


class TestCancel:
    def test_a_queued_job_cancelled_never_runs(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None, process=True)
        gate: Chan[None] = Chan(0, process=True)
        first = sched.spawn(held, report, gate)
        drain(report, 1)
        queued = sched.spawn(held, report, gate)
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 1)
        queued.cancel()
        with pytest.raises(StoppedError):
            queued.wait(DUE)
        gate.close()
        first.wait(DUE)
        assert len(report) == 0  # the cancelled job never reported

    def test_a_running_job_cancelled_is_stopped_in_its_worker(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None, process=True)
        running = sched.spawn(until_stopped, report)
        drain(report, 1)
        running.cancel()
        with pytest.raises(StoppedError):
            running.wait(DUE)
        assert sched.spawn(pid).wait(DUE) > 0  # its slot was freed


class TestStop:
    def test_stop_fails_the_jobs_not_ended(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None, process=True)
        running = sched.spawn(until_stopped, report)
        drain(report, 1)
        queued = sched.spawn(pid)
        sched.stop()
        for t in (running, queued):
            with pytest.raises(StoppedError):
                t.wait(DUE)
        with pytest.raises(RuntimeError, match="stopped"):
            sched.spawn(pid)


class TestRefused:
    def test_a_function_that_does_not_pickle(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="pickled"):
            sched.spawn(lambda: 1)

    def test_arguments_that_do_not_pickle_fail_the_job(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError):
            sched.spawn(identity, threading.Lock()).wait(DUE)
        assert sched.spawn(identity, 1).wait(DUE) == 1


class FirstWorkerOnly(SchedulerPolicy):
    """A policy of a user's own: one worker takes every job, however busy."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        ready = [w for w in load.workers if w.ready and w.free(lane) > 0]
        return min((w.id for w in ready), default=None)

    def start(self, load: SchedulerLoad) -> int:
        return 1 if not load.workers else 0


class TestPolicy:
    def test_a_policy_of_ones_own_decides(self, rt: Runtime) -> None:
        sched = Scheduler(rt, FirstWorkerOnly(max_workers=4, sync_slots=4))
        report: Chan[int] = Chan(None, process=True)
        gate: Chan[None] = Chan(0, process=True)
        tasks = [sched.spawn(held, report, gate) for _ in range(4)]
        assert len(set(drain(report, 4))) == 1
        gate.close()
        for t in tasks:
            t.wait(DUE)
