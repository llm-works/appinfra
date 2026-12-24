# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Task.ended(): a Promise of a task's end, selected with other waits, for
each kind of task and each way a task ends."""

from __future__ import annotations

import asyncio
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
    ChanRecv,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    TaskLostError,
    aselect,
    select,
    this_task,
    uninterrupted,
)
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each child."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.cancel(DUE).join()


# -- what the tasks call: module level, so a child imports them ----------------


def gated(gate: Chan[None]) -> int:
    """Return 7 once *gate* is closed."""
    with contextlib.suppress(ChanClosedError):
        gate.recv(timeout=DUE, stop=this_task().stop)
    return 7


async def agated(gate: Chan[None]) -> int:
    """gated(), on the loop."""
    with contextlib.suppress(ChanClosedError):
        await gate.arecv(timeout=DUE)
    return 7


def fails() -> None:
    raise ValueError("its own")


def on_thread(rt: Runtime, gate: Chan[None]) -> Task:
    return rt.spawn(gated, gate)


def on_loop(rt: Runtime, gate: Chan[None]) -> Task:
    return rt.spawn(agated, gate)


def in_process(rt: Runtime, gate: Chan[None]) -> Task:
    return rt.spawn(gated, gate, target=Target.ISOLATED)


def in_worker(rt: Runtime, gate: Chan[None]) -> Task:
    return Scheduler(rt, SchedulerPolicy(max_workers=1)).spawn(gated, gate)


Spawn = Callable[[Runtime, Chan[None]], Task]
SPAWNS = [on_thread, on_loop, in_process, in_worker]


def end_of(task: Task) -> TaskDone:
    """The task's end, waited for through ended() alone."""
    with task.ended() as end:
        return end.wait(DUE)


class TestTheEnd:
    @pytest.mark.parametrize("spawn", SPAWNS)
    def test_ends_a_select_as_the_task_ends(self, rt: Runtime, spawn: Spawn) -> None:
        gate: Chan[None] = Chan(0)
        idle: Chan[None] = Chan(0)
        task = spawn(rt, gate)
        with task.ended() as end:
            gate.close()
            index, got = select(ChanRecv(idle), ChanRecv(end), timeout=DUE)
        assert index == 1
        done = got.wait(0)
        assert (done.task_id, done.result, done.error) == (task.id, 7, None)

    def test_of_a_task_that_has_ended_is_settled_at_once(self, rt: Runtime) -> None:
        task = rt.spawn(gated, Chan(0, process=False))
        task.cancel().join(DUE)
        with task.ended() as end:
            assert end.is_settled()

    def test_carries_a_failure_without_raising_it(self, rt: Runtime) -> None:
        task = rt.spawn(fails, name="fails")
        done = end_of(task)
        assert (done.task_id, done.name) == (task.id, "fails")
        assert isinstance(done.error, ValueError)
        assert done.result is None

    def test_carries_a_stop(self, rt: Runtime) -> None:
        task = rt.spawn(gated, Chan(0, process=False))
        task.cancel()
        assert isinstance(end_of(task).error, StoppedError)

    def test_is_told_for_a_detached_task(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(0, process=False)
        task = rt.spawn(gated, gate)
        task.detach()
        gate.close()
        assert end_of(task).result == 7

    def test_of_a_lost_task_is_its_loss(self, rt: Runtime) -> None:
        release = threading.Event()
        entered = threading.Event()

        def deaf() -> str:
            entered.set()
            release.wait(DUE)
            return "late"

        task = rt.spawn(deaf)
        try:
            assert entered.wait(DUE)
            with task.ended() as end:
                task.kill()
                done = end.wait(DUE)
        finally:
            release.set()
        assert isinstance(done.error, TaskLostError) and done.cancelled
        assert done.overdue is None  # the first end, not the late one


def deaf(up: Chan[None], gate: Chan[None]) -> int:
    """Return 7 once *gate* is closed, whatever its stop; *up* as it begins."""
    up.send(None, timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        gate.recv(timeout=DUE)
    return 7


@uninterrupted
async def adeaf(up: Chan[None], gate: Chan[None]) -> int:
    """deaf(), on the loop."""
    await up.asend(None, timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        await gate.arecv(timeout=DUE)
    return 7


def cancels_its_own(up: Chan[None], gate: Chan[None], ids: Chan[int]) -> bool:
    """Spawn a deaf() here and cancel it as it runs; whether it ended in time."""
    task = this_task().spawn(deaf, up, gate, target=Target.LOCAL)
    up.recv(timeout=DUE)
    task.cancel(DUE)
    ids.send(task.id, timeout=DUE)
    return task.join(DUE)


class TestCancelled:
    """TaskDone.cancelled: a cancel or a kill came before the end."""

    @pytest.mark.parametrize("cancels", [True, False])
    @pytest.mark.parametrize(
        ("fn", "target"),
        [
            (deaf, Target.LOCAL),
            (adeaf, Target.LOCAL),
            (deaf, Target.ISOLATED),
            (deaf, Target.SCHED),
        ],
    )
    def test_is_told_of_one_that_returned_all_the_same(
        self, rt: Runtime, fn: Callable[..., Any], target: Target, cancels: bool
    ) -> None:
        up, gate, done = Chan[None](1), Chan[None](0), Chan[TaskDone](1)
        spawner = rt
        if target is Target.SCHED:
            spawner = Scheduler(rt, SchedulerPolicy(max_workers=1))
        task = spawner.spawn(fn, up, gate, done=done, target=target)
        up.recv(timeout=DUE)
        if cancels:
            task.cancel(DUE)
        gate.close()
        end = done.recv(timeout=DUE)
        assert (end.result, end.error, end.cancelled) == (7, None, cancels)
        assert end_of(task) == end

    def test_is_told_of_one_that_was_stopped(self, rt: Runtime) -> None:
        task = rt.spawn(gated, Chan(0, process=False))
        assert end_of(task.cancel()).cancelled

    def test_is_told_of_one_killed(self, rt: Runtime) -> None:
        up: Chan[None] = Chan(1)
        task = rt.spawn(deaf, up, Chan[None](0), target=Target.ISOLATED)
        up.recv(timeout=DUE)
        assert end_of(task.kill()).cancelled

    @pytest.mark.parametrize("kind", [TaskKind.LOOP, TaskKind.PROCESS])
    def test_is_told_of_one_whose_scheduler_was_stopped(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        up, gate = Chan[None](1), Chan[None](0)
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=kind)
        task = sched.spawn(deaf, up, gate)
        up.recv(timeout=DUE)
        sched.cancel(DUE)
        gate.close()
        end = end_of(task)
        assert (end.result, end.error, end.cancelled) == (7, None, True)

    @pytest.mark.parametrize("fn", [fails, os.getpid])
    def test_is_not_told_of_a_cancel_after_the_end(
        self, rt: Runtime, fn: Callable[[], Any]
    ) -> None:
        task = rt.spawn(fn)
        assert task.join(DUE)
        assert not end_of(task.cancel()).cancelled

    def test_is_told_of_a_cancel_in_the_process_it_runs_in(self, rt: Runtime) -> None:
        up, gate, ids = Chan[None](1), Chan[None](0), Chan[int](1)
        with Scope(rt) as scope:
            child = scope.spawn(cancels_its_own, up, gate, ids, target=Target.ISOLATED)
            task_id = ids.recv(timeout=DUE)
            (task,) = [t for t in scope.tasks if t.id == task_id]
            gate.close()  # only now: it runs until this has its handle
            assert end_of(task).cancelled
            assert child.wait(DUE)


class TestTheBlock:
    def test_leaving_it_unregisters_the_end(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(0, process=False)
        task = rt.spawn(gated, gate)
        with task.ended() as end:
            pass
        assert not task._t.wakes  # nothing of the wait is left on the task
        with pytest.raises(ChanClosedError):  # a wait past the block: not a hang
            end.wait(0)
        gate.close()
        assert task.join(DUE)
        with pytest.raises(ChanClosedError):  # the end came too late for it
            end.wait(0)

    def test_an_end_within_it_is_kept_past_it(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(0, process=False)
        task = rt.spawn(gated, gate)
        with task.ended() as end:
            gate.close()
            end.wait(DUE)
        assert end.wait(0).result == 7

    def test_leaving_it_on_an_error_unregisters_the_end(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(0, process=False)
        task = rt.spawn(gated, gate)
        with pytest.raises(TimeoutError), task.ended() as end:
            end.wait(0)
        assert not task._t.wakes
        gate.close()
        assert task.join(DUE)

    def test_each_block_has_its_own_promise(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(0, process=False)
        task = rt.spawn(gated, gate)
        with task.ended() as first, task.ended() as second:
            assert first is not second
            gate.close()
            assert first.wait(DUE) == second.wait(DUE)


class TestOnALoop:
    def test_aselect_takes_it(self, rt: Runtime) -> None:
        gate: Chan[None] = Chan(0)
        idle: Chan[None] = Chan(0)
        task = rt.spawn(gated, gate)

        async def waits() -> tuple[int, TaskDone]:
            with task.ended() as end:
                gate.close()
                index, got = await aselect(ChanRecv(idle), ChanRecv(end), timeout=DUE)
            return index, got.wait(0)

        index, done = asyncio.run(waits())
        assert index == 1 and done.result == 7
