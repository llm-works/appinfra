# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Task.state through a runtime: as each kind of end leaves it, a task not
placed yet, and a stop set through another process's handle."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    TaskKind,
    TaskState,
    this_task,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.scheduler import HeldWorkers
from tests.helpers.wait import wait_until

# Seconds a wait may take at most: the failure path
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    # No test here waits for a kill's loss past its timer: that is the
    # failure path; a thread task is lost at once
    runtime = Runtime(quiet_lg(), local_config(kill_timeout=DUE))
    runtime.start()
    yield runtime
    runtime.cancel(DUE).join()


def held_worker(rt: Runtime, starts: Chan[None]) -> Scheduler:
    """A Scheduler in its own process, its one worker ready at a value on *starts*."""
    policy = SchedulerPolicy(max_workers=1)
    return HeldWorkers(rt, policy, starts, TaskKind.PROCESS)


# -- what the tasks call: module level, so a child imports them ----------------


def held(gate: Chan[None]) -> int:
    """Wait for the gate, whatever the stop says; then return."""
    gate.recv(timeout=DUE)
    return 7


def enters_held(entered: Chan[None], gate: Chan[None]) -> int:
    """Say the call has begun, then held()."""
    entered.send(None, timeout=DUE)
    return held(gate)


def fails() -> None:
    raise ValueError("no")


async def sleeps() -> None:
    await asyncio.sleep(DUE)


def fails_once_told(gate: Chan[None]) -> None:
    gate.recv(timeout=DUE)
    raise ValueError("no")


def spawns_one_here(gate: Chan[None]) -> None:
    """In a worker: spawn fails_once_told() here, in the main process's scope."""
    this_task().spawn(fails_once_told, gate, target=Target.LOCAL)


def reads_its_handle(gate: Chan[None], ask: Chan[None], said: Chan[str]) -> None:
    """In a process task: spawn held() through the main runtime, say so, and
    on each ask send the state its handle here reads."""
    task = this_task().spawn(held, gate, target=Target.ISOLATED)
    task.wait_accepted(DUE)
    said.send(task.state.name, timeout=DUE)
    ask.recv(timeout=DUE)
    said.send(task.state.name, timeout=DUE)
    task.wait(DUE)


class TestState:
    def test_a_task_told_to_stop_stops_when_it_returns(self, rt: Runtime) -> None:
        """Running until told, stopping until its call has ended: one that
        returns on its stop has succeeded."""
        entered: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        task = rt.spawn(enters_held, entered, gate)
        entered.recv(timeout=DUE)
        assert task.state is TaskState.RUNNING
        task.cancel()
        assert task.state is TaskState.STOPPING
        gate.send(None)
        assert task.wait(DUE) == 7
        assert task.state is TaskState.SUCCEEDED

    def test_one_that_raised_has_failed(self, rt: Runtime) -> None:
        task = rt.spawn(fails)
        assert task.join(DUE)
        assert task.state is TaskState.FAILED

    def test_one_its_stop_ended_is_stopped(self, rt: Runtime) -> None:
        task = rt.spawn(sleeps)
        assert task.cancel().join(DUE)
        assert task.state is TaskState.STOPPED

    def test_one_killed_and_still_running_is_lost(self, rt: Runtime) -> None:
        entered: Chan[None] = Chan(None)
        gate: Chan[None] = Chan(None)
        task = rt.spawn(enters_held, entered, gate)
        entered.recv(timeout=DUE)
        try:
            assert task.kill().join(DUE)
            assert task.state is TaskState.LOST
        finally:
            gate.send(None)

    def test_a_job_no_worker_has_is_pending(self, rt: Runtime) -> None:
        """Nor one given to a worker that is still starting."""
        starts, gate = Chan[None](None), Chan[None](None)
        sched = held_worker(rt, starts)
        job = sched.spawn(held, gate)
        assert job.state is TaskState.PENDING
        starts.send(None)
        job.wait_accepted(DUE)
        assert job.state is not TaskState.PENDING
        gate.send(None)
        assert job.wait(DUE) == 7


def test_a_job_its_scheduler_fails_as_it_ends_has_failed(rt: Runtime) -> None:
    """Its own stop did not end it: a StoppedError, read as a failure."""
    sched = held_worker(rt, Chan(None))  # which never gets ready
    job = sched.spawn(held, Chan[None](None))
    sched.cancel()
    assert job.join(DUE)
    with pytest.raises(StoppedError):
        job.wait(0)
    assert job.state is TaskState.FAILED


def test_a_handle_not_told_the_outcome_reads_ended(rt: Runtime) -> None:
    """A worker's own task, held in a scope here: its outcome stays there."""
    gate: Chan[None] = Chan(None)
    sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.PROCESS)
    with Scope(rt) as scope:
        sched.spawn(spawns_one_here, gate, scope=scope).wait(DUE)
        assert wait_until(lambda: len(scope.tasks) == 1, DUE)
        (joined,) = scope.tasks
        gate.send(None)
        assert joined.join(DUE)
        assert joined.state is TaskState.ENDED


def test_a_stop_set_through_another_process_shows_there_as_the_end(
    rt: Runtime,
) -> None:
    """The child's handle is told the end, not the stop the main process set."""
    gate: Chan[None] = Chan(None)
    ask: Chan[None] = Chan(None)
    said: Chan[str] = Chan(None)
    with Scope(rt) as scope:
        call = (reads_its_handle, gate, ask, said)
        asker = rt.spawn(*call, target=Target.ISOLATED, scope=scope)
        assert said.recv(timeout=DUE) == "RUNNING"
        assert wait_until(lambda: len(scope.tasks) == 2, DUE)
        (task,) = [held for held in scope.tasks if held != asker]
        task.cancel()
        assert task.state is TaskState.STOPPING
        ask.send(None)
        assert said.recv(timeout=DUE) == "RUNNING"
        gate.send(None)
        assert asker.join(DUE)
