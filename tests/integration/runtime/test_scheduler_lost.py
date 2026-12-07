# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler job lost in its worker: its Task ends with a TaskLostError,
and its worker, which keeps the job's slot, takes no more jobs and is killed
once its other jobs have ended."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import threading
from collections.abc import Callable, Iterator

import pytest

from appinfra.log import LogConfig, Logger, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Config,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    TaskDone,
    TaskLostError,
)
from appinfra.runtime.scheduler.worker import DONE

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


def _lg() -> Logger:
    """A real logger: it is carried into each worker, which a mock cannot be."""
    return LoggerFactory.create_root(LogConfig.from_params(level="error"))


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime, and so its workers', whose hard stops are given no time:
    what one did not end at once is lost."""
    runtime = Runtime(_lg(), Config(kill_timeout=0))
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


@pytest.fixture
def patient_rt() -> Iterator[Runtime]:
    """A runtime with the default kill_timeout: none is lost during a test."""
    runtime = Runtime(_lg())
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


@pytest.fixture
def gate() -> Iterator[Chan[None]]:
    """What the held jobs wait on, closed as the test ends."""
    chan: Chan[None] = Chan(None)
    yield chan
    chan.close()


# -- jobs: module level, so a worker imports them -----------------------------


def pid() -> int:
    return os.getpid()


def deaf(report: Chan[int], gate: Chan[None]) -> str:
    """Report this worker's pid, then wait for the gate to close, in an empty
    context: its stop does not end the wait."""
    report.send(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        contextvars.Context().run(gate.recv, DUE)
    return "late"


async def aheld(report: Chan[int], gate: Chan[None]) -> int:
    await report.asend(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        await gate.arecv(timeout=DUE)
    return os.getpid()


async def swallows(report: Chan[int]) -> None:
    """Report this worker's pid, then swallow every interruption, for ever."""
    await report.asend(os.getpid(), timeout=DUE)
    while True:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()


def until(predicate: Callable[[], bool]) -> None:
    """Poll *predicate* until true, for DUE seconds at most: the failure
    path. For a state change in the scheduler, which signals nothing."""
    deadline = threading.Event()
    timer = threading.Timer(DUE, deadline.set)
    timer.start()
    try:
        while not predicate():
            assert not deadline.wait(0.01), "the condition never held"
    finally:
        timer.cancel()


class TestASyncJobLost:
    def test_its_task_ends_with_a_lost_error(
        self, rt: Runtime, gate: Chan[None]
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        done: Chan[TaskDone] = Chan(2)
        task = sched.spawn(deaf, report, gate, done=done)
        report.recv(timeout=DUE)
        assert task.kill().join(DUE)
        end = done.recv(timeout=DUE)
        assert end.task_id == task.id and end.result is None
        assert isinstance(end.error, TaskLostError)
        assert end.error.task_id == task.id

    def test_its_worker_takes_no_more_jobs_and_is_killed(
        self, rt: Runtime, gate: Chan[None]
    ) -> None:
        """With no other job on it, at once: the next job gets a new worker."""
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(deaf, report, gate)
        worker_pid = report.recv(timeout=DUE)
        (worker,) = sched._workers.values()  # Private
        assert task.kill().join(DUE)
        until(lambda: worker.id not in sched._workers)  # Private
        assert worker.retiring
        assert sched.spawn(pid).wait(DUE) != worker_pid

    def test_its_worker_ends_its_other_jobs_first(
        self, rt: Runtime, gate: Chan[None]
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        other_gate: Chan[None] = Chan(None)
        other = sched.spawn(aheld, report, other_gate)
        task = sched.spawn(deaf, report, gate)
        worker_pid, same = report.recv(timeout=DUE), report.recv(timeout=DUE)
        assert worker_pid == same
        (worker,) = sched._workers.values()  # Private
        assert task.kill().join(DUE)
        until(lambda: worker.retiring)
        assert worker.id in sched._workers  # Private: its other job runs on
        other_gate.close()
        assert other.wait(DUE) == worker_pid
        until(lambda: worker.id not in sched._workers)  # Private

    def test_its_done_channel_hears_how_its_function_ended_after_all(
        self, rt: Runtime, gate: Chan[None]
    ) -> None:
        """Its worker is kept by another job, so the function can return."""
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        done: Chan[TaskDone] = Chan(2)
        other_gate: Chan[None] = Chan(None)
        other = sched.spawn(aheld, report, other_gate)
        task = sched.spawn(deaf, report, gate, done=done)
        report.recv(timeout=DUE), report.recv(timeout=DUE)
        try:
            assert task.kill().join(DUE)
            assert isinstance(done.recv(timeout=DUE).error, TaskLostError)
            gate.close()
            assert done.recv(timeout=DUE) == TaskDone(task.id, None, "late", None)
        finally:
            other_gate.close()
        other.wait(DUE)


class TestAnAsyncJobLost:
    def test_its_worker_is_retired_and_ends_its_other_job_first(
        self, rt: Runtime, gate: Chan[None]
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        other = sched.spawn(aheld, report, gate)
        task = sched.spawn(swallows, report)
        worker_pid, _ = report.recv(timeout=DUE), report.recv(timeout=DUE)
        (worker,) = sched._workers.values()  # Private
        task.kill()
        until(lambda: worker.retiring and len(worker.lost) == 1)
        assert worker.id in sched._workers  # Private: its other job runs on
        gate.close()
        assert other.wait(DUE) == worker_pid
        until(lambda: worker.id not in sched._workers)  # Private
        assert task.join(DUE)  # with its worker, if not lost before

    def test_one_alone_on_its_worker_ends_as_the_worker_is_killed(
        self, rt: Runtime
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(swallows, report)
        worker_pid = report.recv(timeout=DUE)
        assert task.kill().join(DUE)
        assert sched.spawn(pid).wait(DUE) != worker_pid


class TestALossTheWorkerReports:
    def test_it_retires_the_worker_as_one_seen_here_does(
        self, patient_rt: Runtime, gate: Chan[None]
    ) -> None:
        """The worker's report comes before the job's Task is lost here:
        alone on its worker, the job ends as that worker is killed."""
        sched = Scheduler(patient_rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(deaf, report, gate)
        report.recv(timeout=DUE)
        (worker,) = sched._workers.values()  # Private
        (jid,) = worker.jobs
        sched._events.send((DONE, jid, None, TaskLostError(1)))  # Private
        until(lambda: worker.id not in sched._workers)  # Private
        assert worker.retiring and worker.lost == {jid}
        assert task.join(DUE)
