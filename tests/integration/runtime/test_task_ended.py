# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Task.ended(): a Promise of a task's end, selected with other waits, for
each kind of task and each way a task ends."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ChanRecv,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskLostError,
    aselect,
    select,
    this_task,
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
    runtime.shutdown(timeout=DUE)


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
        assert isinstance(done.error, TaskLostError)
        assert done.overdue is None  # the first end, not the late one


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
