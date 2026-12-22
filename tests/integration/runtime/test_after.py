# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""After: a gate in front of something that spawns. A task spawned through
it is pending until a Promise is settled: launched once it has a value,
stopped without its call if it fails."""

from __future__ import annotations

import gc
import threading
import weakref
from collections.abc import Iterator

import pytest

from appinfra.runtime import (
    After,
    Chan,
    Pool,
    Promise,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    TaskState,
    this_task,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


class Typed(Task):
    """A Scope's task_type."""


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), local_config()) as runtime:
        yield runtime


def one_worker(rt: Runtime) -> Scheduler:
    """The runtime's spawner: one process worker, one sync slot."""
    return Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.PROCESS)


@pytest.fixture
def sched_rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), spawner=one_worker) as runtime:
        yield runtime


def double(n: int) -> int:
    return n * 2


def reports(ran: Chan[str]) -> None:
    ran.send("ran", timeout=DUE)


def parks() -> None:
    """Waits for its stop."""
    this_task().stop.wait(DUE)


def reports_then_parks(ran: Chan[str]) -> None:
    """Reports "ran", then waits for its stop."""
    ran.send("ran", timeout=DUE)
    this_task().stop.wait(DUE)


def spawns_a_child(ids: Chan[int]) -> None:
    """Spawns a task through this_task() and reports its id."""
    ids.send(this_task().spawn(parks).id, timeout=DUE)


def refuses_a_promise_of_another_process(go: Promise[None]) -> str:
    """In a process task: After on a Promise of the main process."""
    try:
        After(this_task(), go)
    except TypeError:
        return "refused"
    return "taken"


def gates_in_its_own_process(n: int, target: Target) -> int:
    """In a process task or a job: a task gated on a Promise made here."""
    go: Promise[None] = Promise()
    task = After(this_task(), go).spawn(double, n, target=target)
    go.settle(None)
    return task.wait(DUE)


class TestGate:
    def test_a_task_is_pending_until_the_promise_has_a_value(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        task = After(rt, go).spawn(double, 21)
        assert task.state is TaskState.PENDING
        go.settle(None)
        assert task.wait(DUE) == 42

    def test_a_promise_settled_already_launches_it_at_once(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        go.settle(None)
        assert After(rt, go).spawn(double, 4).wait(DUE) == 8

    def test_a_failed_promise_stops_it_without_its_call(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        ran: Chan[str] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        task = After(rt, go).spawn(reports, ran, done=done)
        go.fail(ValueError("no"))
        assert isinstance(done.recv(timeout=DUE).error, StoppedError)
        assert task.state is TaskState.STOPPED
        assert len(ran) == 0

    def test_one_cancelled_while_pending_lets_go_of_the_promise(
        self, rt: Runtime
    ) -> None:
        go: Promise[None] = Promise()
        ran: Chan[str] = Chan(None)
        task = After(rt, go).spawn(reports, ran)
        task.cancel()
        assert task.join(DUE) and task.state is TaskState.STOPPED
        assert not go._chan._state.receivers  # its gate's waiter is gone
        go.settle(None)
        assert len(ran) == 0

    def test_an_open_gate_is_let_go_while_its_task_runs(self, rt: Runtime) -> None:
        # The promise is still held: the task must not hold the gate alive
        go: Promise[None] = Promise()
        ran: Chan[str] = Chan(None)
        gate = After(rt, go)
        task = gate.spawn(reports_then_parks, ran)
        opened = weakref.ref(gate)
        del gate
        go.settle(None)
        assert ran.recv(timeout=DUE) == "ran"

        def gone() -> bool:
            gc.collect()
            return opened() is None

        # rt-io may still be on the calls it ran to open the gate: no event
        # tells when it has let go of them
        assert wait_until(gone, DUE)
        task.cancel()
        task.join(DUE)

    def test_a_kill_while_pending_ends_it_without_its_call(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        ran: Chan[str] = Chan(None)
        task = After(rt, go).spawn(reports, ran)
        task.kill()
        assert task.join(DUE) and task.state is TaskState.STOPPED
        assert not go._chan._state.receivers  # its gate's waiter is gone
        go.settle(None)
        assert len(ran) == 0

    def test_each_task_waits_on_the_same_promise(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        after = After(rt, go)
        tasks = [after.spawn(double, n) for n in range(3)]
        go.settle(None)
        assert [task.wait(DUE) for task in tasks] == [0, 2, 4]

    def test_a_pending_task_takes_no_slot_of_a_pool_behind_it(
        self, rt: Runtime
    ) -> None:
        go: Promise[None] = Promise()
        pool = Pool(rt, limit=1)
        gated = After(pool, go).spawn(double, 1)
        assert pool.spawn(double, 2).wait(DUE) == 4  # the slot was free
        go.settle(None)
        assert gated.wait(DUE) == 2

    def test_a_failed_promise_behind_a_pool_gives_its_slot_back(
        self, rt: Runtime
    ) -> None:
        # The pool's gate first: the slot is taken before the promise's gate
        go: Promise[None] = Promise()
        pool = Pool(After(rt, go), limit=1)
        first = pool.spawn(double, 1)
        go.fail(ValueError("no"))
        assert first.join(DUE) and first.state is TaskState.STOPPED
        second = pool.spawn(double, 2)  # pending for good, had the slot leaked
        assert second.join(DUE) and second.state is TaskState.STOPPED

    def test_a_failed_promise_in_front_of_a_pool_takes_no_slot(
        self, rt: Runtime
    ) -> None:
        go: Promise[None] = Promise()
        pool = Pool(rt, limit=1)
        gated = After(pool, go).spawn(double, 1)
        go.fail(ValueError("no"))
        assert gated.join(DUE) and gated.state is TaskState.STOPPED
        assert pool.spawn(double, 2).wait(DUE) == 4

    def test_a_failed_promise_lets_the_tasks_scope_join(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        scope = Scope(rt)
        task = After(rt, go).spawn(double, 1, scope=scope)
        go.fail(ValueError("no"))
        assert task.join(DUE) and task.state is TaskState.STOPPED
        assert scope.task(task.id) is None
        assert scope.cancel().join(DUE)

    def test_what_its_task_spawns_is_in_the_tasks_scope(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        go.settle(None)
        ids: Chan[int] = Chan(None)
        scope = Scope(rt)
        After(rt, go).spawn(spawns_a_child, ids, scope=scope)
        child = scope.task(ids.recv(timeout=DUE))
        assert child is not None  # in the scope, as through a Pool
        assert scope.cancel().join(DUE)
        assert not child.alive()

    def test_a_scope_holds_its_task_as_the_scopes_class(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        with Scope(rt, task_type=Typed) as scope:
            task = After(rt, go).spawn(double, 1, scope=scope)
            assert isinstance(task, Typed)
            assert scope.task(task.id) is task  # held while pending
            go.settle(None)
            assert task.wait(DUE) == 2


class TestRaces:
    def test_a_cancel_racing_the_settle_ends_each_task_once(self) -> None:
        # Its own runtime: once shut down, every end it told is on the Chan
        count = 200
        done: Chan[TaskDone] = Chan(None)
        with Runtime(quiet_lg(), local_config()) as runtime:
            go: Promise[None] = Promise()
            after = After(runtime, go)
            tasks = [after.spawn(double, n, done=done) for n in range(count)]
            canceller = threading.Thread(
                target=lambda: [task.cancel() for task in tasks[::2]]
            )
            canceller.start()
            go.settle(None)
            canceller.join(DUE)
            assert not canceller.is_alive()
            ids = [done.recv(timeout=DUE).task_id for _ in range(count)]
        assert sorted(ids) == sorted(task.id for task in tasks)
        assert len(done) == 0  # no second end


class TestAcrossProcesses:
    def test_a_promise_of_another_process_is_refused(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        task = rt.spawn(
            refuses_a_promise_of_another_process, go, target=Target.ISOLATED
        )
        assert task.wait(DUE) == "refused"

    def test_a_pending_isolated_task_is_launched_from_rt_io(self, rt: Runtime) -> None:
        go: Promise[None] = Promise()
        task = After(rt, go).spawn(double, 4, target=Target.ISOLATED)
        assert task.state is TaskState.PENDING
        go.settle(None)  # its launch starts the process from rt-io
        assert task.wait(DUE) == 8

    def test_a_process_task_gates_a_task_on_its_own_promise(self, rt: Runtime) -> None:
        call = (gates_in_its_own_process, 5, Target.LOCAL)
        assert rt.spawn(*call, target=Target.ISOLATED).wait(DUE) == 10

    def test_a_pending_sched_task_holds_no_worker(self, sched_rt: Runtime) -> None:
        # One worker with one sync slot: a gated task holding it would keep
        # the plain one from running
        go: Promise[None] = Promise()
        after = After(sched_rt, go)
        gated = [after.spawn(double, n, target=Target.SCHED) for n in range(3)]
        assert sched_rt.spawn(double, 7, target=Target.SCHED).wait(DUE) == 14
        assert all(task.state is TaskState.PENDING for task in gated)
        go.settle(None)
        assert [task.wait(DUE) for task in gated] == [0, 2, 4]

    def test_a_job_gates_a_sched_task_on_its_own_promise(
        self, sched_rt: Runtime
    ) -> None:
        call = (gates_in_its_own_process, 6, Target.SCHED)
        assert sched_rt.spawn(*call, target=Target.SCHED).wait(DUE) == 12
