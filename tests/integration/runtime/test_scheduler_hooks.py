# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler hooks: on_worker_setup() and on_worker_shutdown() run in each
worker process, around the jobs it takes."""

from __future__ import annotations

import contextvars
import os
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanReply,
    Runtime,
    Scheduler,
    SchedulerHooks,
    SchedulerPolicy,
    WorkerInfo,
    this_task,
)

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0

# What a call reports: what was called, its process, the worker, dedicated
Call = tuple[str, int, int, bool]

# What a setup publishes for the jobs of its worker
PUBLISHED: contextvars.ContextVar[str] = contextvars.ContextVar("published")
REQUESTS: contextvars.ContextVar[Chan[ChanReply[str]]] = contextvars.ContextVar(
    "requests"
)


class Reports(SchedulerHooks):
    """Reports each call on *report*; its setup publishes ``worker-<id>``."""

    def __init__(self, report: Chan[Call]) -> None:
        self._report = report

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        PUBLISHED.set(f"worker-{worker.id}")
        self._tell("setup", worker)

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        self._tell("shutdown", worker)

    def _tell(self, hook: str, worker: WorkerInfo) -> None:
        call = (hook, os.getpid(), worker.id, worker.dedicated)
        self._report.send(call, timeout=DUE)


def answer(requests: Chan[ChanReply[str]]) -> None:
    """Answer each request with the name of the thread this task runs on."""
    for reply in requests:
        reply.answer(threading.current_thread().name)


class StartsATask(SchedulerHooks):
    """Its setup spawns a task of the worker's and publishes the Chan it serves."""

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        requests: Chan[ChanReply[str]] = Chan(None, process=False)
        this_task().spawn(answer, requests, name="answers")
        REQUESTS.set(requests)


class SetupRaises(SchedulerHooks):
    def on_worker_setup(self, worker: WorkerInfo) -> None:
        raise ValueError("no setup")


class ShutdownRaises(SchedulerHooks):
    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        raise ValueError("no shutdown")


class HoldsALambda(SchedulerHooks):
    """Cannot be pickled to a worker."""

    def __init__(self) -> None:
        self.fn = lambda: None


# -- jobs: module level, so a worker imports them -----------------------------


def published() -> tuple[int, str | None]:
    return os.getpid(), PUBLISHED.get(None)


async def apublished() -> tuple[int, str | None]:
    return os.getpid(), PUBLISHED.get(None)


def ask() -> str:
    """Ask the task the setup spawned; its thread's name."""
    answered: str = REQUESTS.get().call(lambda reply: reply, timeout=DUE)
    return answered


def reports_itself(report: Chan[Call]) -> None:
    report.send(("job", os.getpid(), 0, False), timeout=DUE)


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker."""
    runtime = Runtime(LoggerFactory.create_root(LogConfig.from_params(level="error")))
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


@pytest.fixture
def report() -> Chan[Call]:
    return Chan(None)


def one_worker(rt: Runtime, hooks: SchedulerHooks, **policy: Any) -> Scheduler:
    """A scheduler of one shared worker, with *hooks*."""
    return Scheduler(rt, SchedulerPolicy(max_workers=1, **policy), hooks=hooks)


class TestSetup:
    @pytest.mark.parametrize("job", [published, apublished])
    def test_a_job_sees_what_the_setup_published(
        self, rt: Runtime, report: Chan[Call], job: Any
    ) -> None:
        """A context variable the setup sets is every job's, sync or async."""
        sched = one_worker(rt, Reports(report))
        _, seen = sched.spawn(job).wait(DUE)
        assert seen == "worker-1"

    def test_it_runs_in_the_worker_before_its_jobs(
        self, rt: Runtime, report: Chan[Call]
    ) -> None:
        sched = one_worker(rt, Reports(report))
        job_pid, _ = sched.spawn(published).wait(DUE)
        hook, setup_pid, wid, dedicated = report.recv(DUE)
        assert (hook, wid, dedicated) == ("setup", 1, False)
        assert setup_pid == job_pid != os.getpid()

    def test_it_runs_once_in_each_worker(self, rt: Runtime, report: Chan[Call]) -> None:
        policy = SchedulerPolicy(max_workers=2, min_workers=2)
        Scheduler(rt, policy, hooks=Reports(report))
        calls = [report.recv(DUE) for _ in range(2)]
        assert [hook for hook, *_ in calls] == ["setup", "setup"]
        assert len({pid for _, pid, _, _ in calls}) == 2
        assert sorted(wid for _, _, wid, _ in calls) == [1, 2]

    def test_a_task_it_spawns_serves_the_workers_jobs(self, rt: Runtime) -> None:
        """Spawned in the setup, it is the worker's own: there for each job."""
        sched = one_worker(rt, StartsATask())
        names = [sched.spawn(ask).wait(DUE) for _ in range(2)]
        assert names[0] == names[1] and names[0].endswith("-answers")

    def test_a_dedicated_worker_runs_it(self, rt: Runtime, report: Chan[Call]) -> None:
        sched = one_worker(rt, Reports(report), min_workers=0)
        _, seen = sched.spawn(published, process=True).wait(DUE)
        _, _, wid, dedicated = report.recv(DUE)
        assert dedicated and seen == f"worker-{wid}"

    def test_one_that_raises_fails_the_jobs_with_it(self, rt: Runtime) -> None:
        """No job runs on a worker whose setup failed."""
        sched = one_worker(rt, SetupRaises())
        with pytest.raises(ValueError, match="no setup"):
            sched.spawn(published).wait(DUE)

    def test_one_that_raises_fails_a_dedicated_job_alone(self, rt: Runtime) -> None:
        sched = one_worker(rt, SetupRaises(), min_workers=0)
        with pytest.raises(ValueError, match="no setup"):
            sched.spawn(published, process=True).wait(DUE)


class TestShutdown:
    def test_it_runs_in_the_worker_after_its_last_job(
        self, rt: Runtime, report: Chan[Call]
    ) -> None:
        """A worker retired once idle: setup, its job, then shutdown, one process."""
        sched = one_worker(rt, Reports(report), min_workers=0, idle_timeout=0.0)
        sched.spawn(reports_itself, report).wait(DUE)
        calls = [report.recv(DUE) for _ in range(3)]
        assert [hook for hook, *_ in calls] == ["setup", "job", "shutdown"]
        assert len({pid for _, pid, _, _ in calls}) == 1

    def test_one_that_raises_changes_nothing(self, rt: Runtime) -> None:
        """Its worker retires as any, and the next job gets another."""
        sched = one_worker(rt, ShutdownRaises(), min_workers=0, idle_timeout=0.0)
        first, _ = sched.spawn(published).wait(DUE)
        second, _ = sched.spawn(published).wait(DUE)
        assert first > 0 and second > 0


class TestTheHooks:
    def test_a_scheduler_tells_its_hooks(self, rt: Runtime, report: Chan[Call]) -> None:
        hooks = Reports(report)
        assert one_worker(rt, hooks).hooks is hooks

    def test_without_hooks_a_worker_runs_its_jobs(self, rt: Runtime) -> None:
        """The default hooks do nothing: a job sees nothing published."""
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        assert type(sched.hooks) is SchedulerHooks
        assert sched.spawn(published).wait(DUE)[1] is None

    def test_hooks_that_do_not_pickle_are_refused(self, rt: Runtime) -> None:
        with pytest.raises(TypeError, match="pickled to its workers"):
            Scheduler(rt, hooks=HoldsALambda())
