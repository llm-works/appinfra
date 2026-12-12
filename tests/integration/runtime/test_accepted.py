# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's acceptance: Task.wait_accepted() and ``await task.accepted``, for
each kind of task and for one that ends before it is placed."""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import types
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import ANY, MagicMock, call

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Runtime,
    Scheduler,
    SchedulerLane,
    SchedulerPolicy,
    StoppedError,
    StopSignal,
    Target,
    Task,
    TaskKind,
    this_task,
)
from appinfra.runtime.scheduler.stub import ACCEPTED, Stub
from tests.helpers.runtime import local_config

# Seconds a wait may take at most: the failure path
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each child."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        # No test here waits for a kill's loss: its timer is the failure path
        local_config(kill_timeout=DUE),
    )
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


def one_at_a_time(rt: Runtime, kind: TaskKind) -> Scheduler:
    """One worker that runs one sync job; a second one waits in the queue."""
    return Scheduler(rt, SchedulerPolicy(max_workers=1), kind=kind)


# -- what the tasks call: module level, so a child imports them ----------------


def pid() -> int:
    return os.getpid()


def held(report: Chan[int], gate: Chan[None]) -> int:
    """Report this process's pid, then wait for the gate to close."""
    report.send(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        gate.recv(timeout=DUE, stop=this_task().stop)
    return os.getpid()


async def awaits_accepted(task: Task) -> bool:
    await task.accepted
    return True


async def waits_accepted_on_the_loop(task: Task) -> str:
    """What wait_accepted() raises on a loop's thread, for a task not placed."""
    try:
        task.wait_accepted(DUE)
    except RuntimeError as e:
        return str(e)
    return "not raised"


def accepted_from_a_child(target: Target) -> tuple[int, int]:
    """In a child: this pid, and that of a task the main runtime spawned,
    waited for only once it was accepted."""
    task = this_task().spawn(pid, target=target)
    task.wait_accepted(DUE)
    return os.getpid(), task.wait(DUE)


def function_of_a_module_made_here() -> Callable[..., Any]:
    """A function the main process cannot import: its module is made here."""
    module = types.ModuleType("made_in_the_child")
    exec("def fn(): pass", module.__dict__)
    sys.modules[module.__name__] = module
    fn: Callable[..., Any] = module.fn
    return fn


def refused_from_a_child() -> str:
    """In a child: what the acceptance wait raises for a task the main
    runtime cannot make."""
    task = this_task().spawn(function_of_a_module_made_here(), target=Target.ISOLATED)
    try:
        task.wait_accepted(DUE)
    except Exception as e:
        return type(e).__name__
    return "accepted"


def raises(error: BaseException | None) -> None:
    raise ValueError("an acceptance callback's own")


def queued(sched: Scheduler) -> bool:
    return sched.load().queued[SchedulerLane.SYNC] == 1


def until(predicate: Callable[[], bool]) -> None:
    """Poll *predicate* until true: the deadline is the failure path. For a
    state change in the scheduler, which signals nothing outside it."""
    deadline = threading.Event()
    timer = threading.Timer(DUE, deadline.set)
    timer.start()
    try:
        while not predicate():
            assert not deadline.wait(0.01), "the condition never held"
    finally:
        timer.cancel()


class Pending:
    """A scheduler whose one worker is held by a first job, and a second job
    no worker has yet."""

    def __init__(self, rt: Runtime, kind: TaskKind) -> None:
        self.sched = one_at_a_time(rt, kind)
        self.gate: Chan[None] = Chan(0)
        report: Chan[int] = Chan(None)
        self.first = self.sched.spawn(held, report, self.gate)
        report.recv(timeout=DUE)
        self.second = self.sched.spawn(pid)
        until(lambda: queued(self.sched))

    def release(self) -> None:
        """Let the first job end: the worker takes the second."""
        self.gate.close()


KINDS = [TaskKind.LOOP, TaskKind.THREAD, TaskKind.PROCESS]


class TestPlacedAtOnce:
    def test_a_thread_task_is_accepted_as_it_is_spawned(self, rt: Runtime) -> None:
        task = rt.spawn(pid)
        task.wait_accepted(0)
        assert task.wait(DUE) == os.getpid()

    def test_a_loop_task_is_accepted_as_it_is_spawned(self, rt: Runtime) -> None:
        task = rt.spawn(awaits_accepted, rt.spawn(pid))
        task.wait_accepted(0)
        assert task.wait(DUE)

    def test_a_process_task_is_accepted_as_it_is_spawned(self, rt: Runtime) -> None:
        task = rt.spawn(pid, target=Target.ISOLATED)
        task.wait_accepted(0)
        assert task.wait(DUE) != os.getpid()

    def test_an_ended_task_stays_accepted(self, rt: Runtime) -> None:
        task = rt.spawn(pid)
        task.wait(DUE)
        task.wait_accepted(0)


class TestSchedulerJob:
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_job_is_accepted_once_a_worker_has_it(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        pending = Pending(rt, kind)
        pending.first.wait_accepted(DUE)
        with pytest.raises(TimeoutError):
            pending.second.wait_accepted(0)
        pending.release()
        pending.second.wait_accepted(DUE)
        assert pending.second.wait(DUE) == pending.first.wait(DUE)

    @pytest.mark.parametrize("kind", KINDS)
    def test_a_job_cancelled_before_it_is_placed_is_not_accepted(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        pending = Pending(rt, kind)
        pending.second.cancel()
        with pytest.raises(StoppedError):
            pending.second.wait_accepted(DUE)
        with pytest.raises(StoppedError):  # every wait, whenever it begins
            pending.second.wait_accepted(0)
        pending.release()

    def test_the_acceptance_is_awaited_on_a_loop(self, rt: Runtime) -> None:
        pending = Pending(rt, TaskKind.LOOP)
        waiting = rt.spawn(awaits_accepted, pending.second)
        assert not waiting.join(0)
        pending.release()
        assert waiting.wait(DUE)

    def test_a_blocking_wait_is_refused_on_a_loop(self, rt: Runtime) -> None:
        pending = Pending(rt, TaskKind.LOOP)
        raised = rt.spawn(waits_accepted_on_the_loop, pending.second).wait(DUE)
        assert "await task.accepted" in raised
        pending.release()

    def test_a_wait_ends_with_the_callers_stop(self, rt: Runtime) -> None:
        pending = Pending(rt, TaskKind.LOOP)
        stop = StopSignal()
        stop.set()
        with pytest.raises(StoppedError):
            pending.second.wait_accepted(DUE, stop=stop)
        pending.release()
        pending.second.wait_accepted(DUE)

    def test_a_wait_that_gives_up_leaves_nothing_on_the_task(self, rt: Runtime) -> None:
        pending = Pending(rt, TaskKind.THREAD)
        for _ in range(3):
            with pytest.raises(TimeoutError):
                pending.second.wait_accepted(0)
        stop = StopSignal()
        stop.set()
        with pytest.raises(StoppedError):
            pending.second.wait_accepted(DUE, stop=stop)
        assert not pending.second._t.on_accepted
        pending.release()
        pending.second.wait_accepted(DUE)

    @pytest.mark.parametrize("kind", KINDS)
    def test_a_job_killed_before_it_is_placed_is_not_accepted_nor_lost(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        pending = Pending(rt, kind)
        # Its call never began: it ends as stopped, here at once; on a PROCESS
        # scheduler, once the scheduler's process has dropped it
        pending.second.kill()
        with pytest.raises(StoppedError):
            pending.second.wait_accepted(DUE)
        assert not pending.second.lost
        pending.release()
        pending.first.wait(DUE)
        with pytest.raises(StoppedError):  # whatever became of the job since
            pending.second.wait_accepted(DUE)

    def test_a_callback_that_raises_keeps_neither_the_next_nor_the_end(
        self, rt: Runtime
    ) -> None:
        pending = Pending(rt, TaskKind.THREAD)
        told: list[BaseException | None] = []
        pending.second._t.when_accepted(raises)
        pending.second._t.when_accepted(told.append)
        pending.second.kill()
        assert [type(error) for error in told] == [StoppedError]
        assert pending.second.join(0)
        pending.release()

    def test_a_wait_refused_on_a_loop_leaves_nothing_on_the_task(
        self, rt: Runtime
    ) -> None:
        pending = Pending(rt, TaskKind.LOOP)
        rt.spawn(waits_accepted_on_the_loop, pending.second).wait(DUE)
        assert not pending.second._t.on_accepted
        pending.release()


class TestSchedulerProcessEnded:
    def test_an_acceptance_that_came_is_told_before_the_job_is_ended(self) -> None:
        stub = Stub.__new__(Stub)  # Private: its thread's last step, without a process
        stub._events, stub._up, stub._error = Chan(None), Chan(1), None
        handle = MagicMock()
        stub._events.send((ACCEPTED, 7), timeout=0)
        stub._ended({7: handle})
        assert handle.mock_calls == [call.accept(), call.settle(None, ANY)]


class TestAskedByAChild:
    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_childs_task_is_accepted_once_the_main_runtime_has_it(
        self, target: Target
    ) -> None:
        """SCHED on a runtime with a spawner, whose worker runs it."""
        lg = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
        spawner = Scheduler if target is Target.SCHED else None
        with Runtime(lg, local_config(), spawner=spawner) as rt:
            child, ran_in = rt.spawn(
                accepted_from_a_child, target, target=Target.ISOLATED
            ).wait(DUE)
        assert len({os.getpid(), child, ran_in}) == 3

    def test_a_task_the_main_runtime_cannot_make_is_not_accepted(
        self, rt: Runtime
    ) -> None:
        raised = rt.spawn(refused_from_a_child, target=Target.ISOLATED).wait(DUE)
        assert raised not in ("accepted", "TimeoutError")
