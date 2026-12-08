# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler hooks: on_worker_setup() and on_worker_shutdown() run in each
worker process, around the jobs it takes."""

from __future__ import annotations

import contextvars
import os
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanReply,
    NotRunningError,
    Runtime,
    Scheduler,
    SchedulerHooks,
    SchedulerPolicy,
    Target,
    Task,
    TaskDone,
    WorkerInfo,
    this_task,
)
from tests.helpers.restore import RestoresWhereMade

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
    while True:
        reply = requests.recv(stop=this_task().stop)
        reply.answer(threading.current_thread().name)


class StartsATask(SchedulerHooks):
    """Its setup spawns a task of the worker's and publishes the Chan it serves."""

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        requests: Chan[ChanReply[str]] = Chan(None, process=False)
        this_task().spawn(answer, requests, name="answers")
        REQUESTS.set(requests)


def waits_for_its_stop() -> None:
    this_task().stop.wait()


class JoinsItsTask(SchedulerHooks):
    """Its setup spawns a task that runs until stopped; its shutdown reports
    on *report* whether the worker was stopped, and whether that task ended."""

    def __init__(self, report: Chan[tuple[bool, bool]]) -> None:
        self._report = report
        self._task: Task | None = None

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        self._task = this_task().spawn(waits_for_its_stop)

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        assert self._task is not None
        # Shorter than the test's wait for the report, for a failure to say why
        ended = self._task.join(DUE / 3)
        self._report.send((worker.stopping, ended))


class SetupRaises(SchedulerHooks):
    def on_worker_setup(self, worker: WorkerInfo) -> None:
        raise ValueError("no setup")


class ShutdownRaises(SchedulerHooks):
    """Its shutdown reports on *report*, then raises."""

    def __init__(self, report: Chan[Call]) -> None:
        self._report = report

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        self._report.send(("shutdown", os.getpid(), worker.id, worker.dedicated))
        raise ValueError("no shutdown")


class ReportsWorkerEnds(Scheduler):
    """Reports the error each worker's task ended with on *ends*."""

    def __init__(
        self,
        rt: Runtime,
        policy: SchedulerPolicy,
        hooks: SchedulerHooks,
        ends: Chan[Any],
    ) -> None:
        self._ends = ends  # Before its first workers start
        super().__init__(rt, policy, hooks=hooks)

    def _worker_ended(self, end: TaskDone) -> None:
        self._ends.send(end.error)
        super()._worker_ended(end)


# What a shutdown reports: whether its worker was stopped, and how a wait it
# made ended ("" for none)
Ending = tuple[bool, str]


class ReportsItsEnd(SchedulerHooks):
    """Its shutdown reports on *report*; with *wait*, after waiting for nothing."""

    def __init__(self, report: Chan[Ending], wait: bool) -> None:
        self._report = report
        self._wait = wait

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        ended = wait_for_nothing() if self._wait else ""
        self._report.send((worker.stopping, ended))


def wait_for_nothing() -> str:
    """How a wait for a value that never comes ends: the error's name."""
    try:
        Chan[None](1, process=False).recv(DUE, stop=this_task().stop)
    except Exception as e:
        return type(e).__name__
    return "received"


class PublishesItsName(SchedulerHooks):
    def __init__(self, name: str) -> None:
        self.name = name

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        PUBLISHED.set(self.name)


class AsyncSetup(SchedulerHooks):
    async def on_worker_setup(self, worker: WorkerInfo) -> None:  # type: ignore[override]
        PUBLISHED.set("never")


class AsyncShutdown(SchedulerHooks):
    async def on_worker_shutdown(self, worker: WorkerInfo) -> None:  # type: ignore[override]
        """Never awaited."""


class AsyncGenSetup(SchedulerHooks):
    async def on_worker_setup(self, worker: WorkerInfo) -> AsyncIterator[None]:  # type: ignore[override]
        """An async generator: called, its body never runs."""
        yield


async def asetup(worker: WorkerInfo) -> None:
    """Never awaited."""


def async_on_the_instance() -> SchedulerHooks:
    """Hooks whose setup is a coroutine function set on the instance."""
    hooks = SchedulerHooks()
    hooks.on_worker_setup = asetup  # type: ignore[method-assign,assignment]
    return hooks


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


def identity(value: Any) -> Any:
    return value


def reports_itself(report: Chan[Call]) -> None:
    report.send(("job", os.getpid(), 0, False), timeout=DUE)


def holds_a_scheduler(rt: Runtime, hooks: SchedulerHooks, up: Chan[None]) -> None:
    """Make a scheduler whose worker is up, then wait: it stops with this task."""
    sched = Scheduler(rt, SchedulerPolicy(max_workers=1, min_workers=1), hooks=hooks)
    sched.spawn(published).wait(DUE)
    up.send(None)
    wait_for_nothing()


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
        _, seen = sched.spawn(published, target=Target.ISOLATED).wait(DUE)
        _, _, wid, dedicated = report.recv(DUE)
        assert dedicated and seen == f"worker-{wid}"

    def test_one_that_raises_fails_the_jobs_with_it(self, rt: Runtime) -> None:
        """No job runs on a worker whose setup failed; shared workers failing
        in a row stop the scheduler."""
        sched = one_worker(rt, SetupRaises())
        with pytest.raises(ValueError, match="no setup"):
            sched.spawn(published).wait(DUE)
        with pytest.raises(NotRunningError):
            sched.spawn(published)

    def test_one_that_raises_fails_a_dedicated_job_alone(self, rt: Runtime) -> None:
        sched = one_worker(rt, SetupRaises(), min_workers=0)
        with pytest.raises(ValueError, match="no setup"):
            sched.spawn(published, target=Target.ISOLATED).wait(DUE)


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

    def test_a_retired_worker_is_not_stopping(self, rt: Runtime) -> None:
        ends: Chan[Ending] = Chan(None)
        hooks = ReportsItsEnd(ends, wait=False)
        sched = one_worker(rt, hooks, min_workers=0, idle_timeout=0.0)
        sched.spawn(published).wait(DUE)
        assert ends.recv(DUE) == (False, "")

    def test_a_stopped_worker_is_stopping_and_cannot_wait(self, rt: Runtime) -> None:
        """Its scheduler stopped: the hook runs stopped, and a wait ends at once."""
        ends: Chan[Ending] = Chan(None)
        up: Chan[None] = Chan(None, process=False)
        holder = rt.spawn(holds_a_scheduler, rt, ReportsItsEnd(ends, wait=True), up)
        up.recv(DUE)
        holder.cancel()
        assert ends.recv(DUE) == (True, "StoppedError")

    def test_a_stopped_workers_task_is_stopping_too(self, rt: Runtime) -> None:
        """The task the setup spawned was told with the worker: the hook joins it."""
        ends: Chan[tuple[bool, bool]] = Chan(None)
        up: Chan[None] = Chan(None, process=False)
        holder = rt.spawn(holds_a_scheduler, rt, JoinsItsTask(ends), up)
        up.recv(DUE)
        holder.cancel()
        assert ends.recv(DUE) == (True, True)

    def test_a_failed_worker_does_not_call_it(self, rt: Runtime) -> None:
        """A runner's failure ends the worker with its other jobs still
        running: the hook is not called, as in a killed worker."""
        ends: Chan[Ending] = Chan(None)
        sched = one_worker(rt, ReportsItsEnd(ends, wait=False))
        with pytest.raises(ValueError, match="restored in another process"):
            sched.spawn(identity, RestoresWhereMade(ValueError)).wait(DUE)
        # The job failed as its worker ended, after any shutdown call
        with pytest.raises(TimeoutError):
            ends.recv(timeout=0)

    def test_one_that_raises_changes_nothing(
        self, rt: Runtime, report: Chan[Call]
    ) -> None:
        """Its error is logged: the worker retires and ends as any."""
        ends: Chan[Any] = Chan(None, process=False)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, idle_timeout=0.0)
        sched = ReportsWorkerEnds(rt, policy, ShutdownRaises(report), ends)
        sched.spawn(published).wait(DUE)
        assert report.recv(DUE)[0] == "shutdown"
        assert ends.recv(DUE) is None


class TestTheHooks:
    def test_they_are_fixed_when_the_scheduler_is_made(self, rt: Runtime) -> None:
        """A change to them later reaches no worker, not even one started after."""
        hooks = PublishesItsName("as made")
        sched = one_worker(rt, hooks, min_workers=0)
        hooks.name = "changed"
        assert sched.spawn(published).wait(DUE)[1] == "as made"

    def test_without_hooks_a_worker_runs_its_jobs(self, rt: Runtime) -> None:
        """The default hooks do nothing: a job sees nothing published."""
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        assert sched.spawn(published).wait(DUE)[1] is None

    def test_hooks_that_do_not_pickle_are_refused(self, rt: Runtime) -> None:
        with pytest.raises(TypeError, match="pickled to its workers"):
            Scheduler(rt, hooks=HoldsALambda())

    @pytest.mark.parametrize(
        "hooks", [AsyncSetup, AsyncShutdown, async_on_the_instance, AsyncGenSetup]
    )
    def test_async_hooks_are_refused(
        self, rt: Runtime, hooks: Callable[[], SchedulerHooks]
    ) -> None:
        """An async def is called, never awaited or iterated: it would do nothing."""
        with pytest.raises(
            TypeError, match="is an? (coroutine|async generator) function"
        ):
            Scheduler(rt, hooks=hooks())
