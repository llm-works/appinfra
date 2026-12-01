# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: jobs run in worker processes, placed and scaled by a Policy;
each job's Task is waited for and cancelled here as any."""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Config,
    ProcessConfig,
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


class PidCallable:
    """A job that is an object whose __call__ is a coroutine function."""

    async def __call__(self) -> int:
        return os.getpid()


async def ticks() -> AsyncIterator[int]:
    """An async generator function: no result for a job to end with."""
    yield 1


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


def spins(report: Chan[int]) -> None:
    """Report this worker's pid, then hold its core without ever looking at
    its token; for DUE seconds at most, the failure path."""
    report.send(os.getpid(), timeout=DUE)
    deadline = time.monotonic() + DUE
    while time.monotonic() < deadline:
        pass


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

    def test_an_object_whose_call_is_async_is_awaited_in_its_worker(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(PidCallable()).wait(DUE) != os.getpid()

    def test_a_job_its_worker_refuses_fails_and_the_worker_goes_on(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="async generator"):
            sched.spawn(ticks).wait(DUE)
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

    def test_workers_that_never_get_ready_stop_the_scheduler(self, rt: Runtime) -> None:
        """A worker dead before it is ready has no job to fail: the jobs
        waiting for one fail once several in a row have, and no more start."""
        sched = NoWorkerStarts(rt, SchedulerPolicy(max_workers=1))
        with pytest.raises(ProcessExitError):
            sched.spawn(pid).wait(DUE)
        assert sched.started == 3
        with pytest.raises(RuntimeError, match="stopped"):
            sched.spawn(pid)

    def test_an_error_serving_fails_the_jobs_with_it(self, rt: Runtime) -> None:
        """A policy's error on the serving task stops the scheduler, the jobs
        failing with it, not with a stop that hides it."""
        sched = Scheduler(rt, FailingRetire(max_workers=1))
        with pytest.raises(ValueError, match="retire failed"):
            sched.spawn(pid).wait(DUE)
        with pytest.raises(RuntimeError, match="stopped"):
            sched.spawn(pid)

    def test_a_timeout_serving_is_an_error_not_a_quiet_wait(self, rt: Runtime) -> None:
        """Only the wait for an event times out quietly: a TimeoutError from
        a policy fails the jobs as any error does."""
        sched = Scheduler(rt, TimingOutPlace(max_workers=1))
        with pytest.raises(TimeoutError, match="place failed"):
            sched.spawn(pid).wait(DUE)


class FailingRetire(SchedulerPolicy):
    """A policy with a bug: retire() raises, on the serving task."""

    def retire(self, load: SchedulerLoad) -> list[int]:
        raise ValueError("retire failed")


class TimingOutPlace(SchedulerPolicy):
    """A policy whose place() times out once a worker is ready to take a job."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        if any(w.ready for w in load.workers):
            raise TimeoutError("place failed")
        return None


def exit_now(*args: Any) -> None:
    """A worker's call that exits before it is ready."""
    os._exit(3)


class NoWorkerStarts(Scheduler):
    """A scheduler whose every worker exits before it is ready."""

    _worker = staticmethod(exit_now)

    def __init__(self, rt: Runtime, policy: SchedulerPolicy) -> None:
        self.started = 0
        super().__init__(rt, policy)

    def _start_worker(self) -> None:
        self.started += 1
        super()._start_worker()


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

    def test_stop_ends_a_worker_whose_job_ignores_its_token(self) -> None:
        """Past the runtime's stop_timeout, the worker is ended by force."""
        config = Config(stop_timeout=0.2, process=ProcessConfig(grace=0.2))
        lg = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
        with Runtime(lg, config) as quick:
            sched = scheduler(quick, max_workers=1)
            report: Chan[int] = Chan(None, process=True)
            sched.spawn(spins, report)
            drain(report, 1)
            (worker,) = sched._workers.values()
            sched.stop()
            until(lambda: not worker.task.alive())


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
