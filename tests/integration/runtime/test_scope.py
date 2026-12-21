# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks that end with their owner. close() stops those still running
and waits for each; a failure stays with its task; ended tasks are dropped."""

from __future__ import annotations

import asyncio
import gc
import sys
import threading
import weakref
from collections.abc import Callable, Iterator
from typing import Any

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
    Spawner,
    StoppedError,
    StopSignal,
    Target,
    Task,
    TaskContext,
    TaskDone,
    TaskKind,
    this_task,
    uninterrupted,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# Rounds a race test runs, each trying the interleaving anew
ROUNDS = 200


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.shutdown()


def process_workers(rt: Runtime) -> Scheduler:
    """A runtime's spawner: one process worker."""
    return Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.PROCESS)


@pytest.fixture
def spawning_rt() -> Iterator[Runtime]:
    """A runtime whose SCHED tasks run in a process worker of its own."""
    with Runtime(quiet_lg(), local_config(), spawner=process_workers) as runtime:
        yield runtime


def parked(entered: threading.Event) -> bool:
    """Signal *entered*, then wait for the task's stop; True if it came."""
    entered.set()
    return this_task().stop.wait(DUE)


def parked_on(entered: Chan[bool]) -> bool:
    """parked(), signalling on a Chan: for a task in another process."""
    entered.send(True)
    return this_task().stop.wait(DUE)


def stubborn(entered: threading.Event, release: threading.Event) -> None:
    """Signal *entered*, then wait for *release*, deaf to the task's stop."""
    entered.set()
    release.wait(DUE)


@uninterrupted
async def deaf(entered: threading.Event, release: threading.Event) -> None:
    """Signal *entered*, then wait for *release*, deaf to the task's stop:
    only a kill ends the task first."""
    entered.set()
    await asyncio.to_thread(release.wait)


def stopped_then_held(entered: threading.Event, release: threading.Event) -> bool:
    """Signal *entered*, wait for the stop, then for *release*: still running
    once stopped. True if the stop came."""
    entered.set()
    stopped = this_task().stop.wait(DUE)
    release.wait(DUE)
    return stopped


def held_once_stopped(stopped: threading.Event, release: threading.Event) -> None:
    """Wait for the stop, signal *stopped* if it came, then wait for *release*."""
    if this_task().stop.wait(DUE):
        stopped.set()
    release.wait(DUE)


def fails() -> None:
    raise ValueError("boom")


def started(scope: Scope, n: int) -> list[Task]:
    """Spawn *n* parked tasks in *scope*, each running once this returns."""
    events = [threading.Event() for _ in range(n)]
    tasks = [scope.spawn(parked, event) for event in events]
    assert all(event.wait(DUE) for event in events)
    return tasks


class TestClose:
    def test_close_stops_every_task_and_waits_for_each(self, rt: Runtime) -> None:
        scope = Scope(rt)
        tasks = started(scope, 3)
        assert scope.close(DUE)
        assert [task.wait(0) for task in tasks] == [True, True, True]  # each stopped

    def test_a_spawn_once_closed_is_refused(self, rt: Runtime) -> None:
        scope = Scope(rt)
        scope.close()
        with pytest.raises(RuntimeError, match="closed"):
            scope.spawn(fails)

    def test_close_gives_up_at_its_timeout(self, rt: Runtime) -> None:
        """A task deaf to its stop is still running: False, and listed."""
        scope = Scope(rt)
        entered, release = threading.Event(), threading.Event()
        task = scope.spawn(stubborn, entered, release)
        assert entered.wait(DUE)
        assert not scope.close(0)
        assert scope.tasks == (task,)
        release.set()
        assert scope.close(DUE)
        assert scope.tasks == ()

    def test_leaving_the_with_block_closes(self, rt: Runtime) -> None:
        with Scope(rt) as scope:
            tasks = started(scope, 2)
        assert not any(task.alive() for task in tasks)

    def test_leaving_kills_what_ignores_its_stop_past_the_timeout(
        self, rt: Runtime
    ) -> None:
        """A thread deaf to its stop is lost at the scope's timeout: the owner
        goes on, and the scope keeps nothing."""
        entered, release = threading.Event(), threading.Event()
        with Scope(rt, timeout=0) as scope:
            task = scope.spawn(stubborn, entered, release)
            assert entered.wait(DUE)
        try:
            assert task.lost and not task.alive()
            assert scope.tasks == ()
        finally:
            release.set()
        assert task.join(DUE)

    def test_one_held_once_it_has_killed_is_killed(self, rt: Runtime) -> None:
        """Held running, as a task a worker announces late is: its cancel
        alone would leave it running."""
        entered, release = threading.Event(), threading.Event()
        with Scope(rt, timeout=0) as scope:
            scope.spawn(stubborn, entered, release)
            assert entered.wait(DUE)

        def running(name: str | None) -> Task:
            up = threading.Event()
            task = rt.spawn(deaf, up, release, name=name)
            assert up.wait(DUE)
            return task

        try:
            late = scope._hold(running, None, running=True)
            assert late.join(DUE)
        finally:
            release.set()

    def test_async_with_kills_what_ignores_its_stop(self, rt: Runtime) -> None:
        entered, release = threading.Event(), threading.Event()

        async def owner() -> Task:
            async with Scope(rt, timeout=0) as scope:
                task = scope.spawn(stubborn, entered, release)
                await rt_wait(entered)
            assert scope.tasks == ()
            return task

        task = rt.spawn(owner).wait(DUE)
        try:
            assert task.lost
        finally:
            release.set()
        assert task.join(DUE)

    def test_close_on_the_loop_with_nothing_running_closes(self, rt: Runtime) -> None:
        """Nothing to wait for: the loop is no reason to refuse."""
        scope = Scope(rt)
        ended = scope.spawn(fails)
        assert ended.join(DUE)

        async def owner() -> bool:
            return scope.close()

        assert rt.spawn(owner).wait(DUE) is True

    def test_close_on_the_loop_cancels_then_refuses(self, rt: Runtime) -> None:
        """A task still running: refused, naming aclose(), once it is cancelled."""
        scope = Scope(rt)
        entered, release = threading.Event(), threading.Event()
        task = scope.spawn(stopped_then_held, entered, release)
        assert entered.wait(DUE)

        async def owner() -> bool:
            return scope.close()

        try:
            with pytest.raises(RuntimeError, match=r"close\(\) .* await aclose\(\)"):
                rt.spawn(owner).wait(DUE)
        finally:
            release.set()
        assert task.wait(DUE) is True  # it saw its stop

    def test_close_waits_once_the_owner_is_stopped(self, rt: Runtime) -> None:
        """On this_task(), the owner's stop reaches the tasks; its close, after
        that stop, still waits for them."""
        entered = threading.Event()
        seen: list[object] = []

        def owner() -> None:
            scope = Scope(this_task())
            child = scope.spawn(parked, entered)
            this_task().stop.wait(DUE)
            seen.extend([scope.close(DUE), child.wait(0)])

        task = rt.spawn(owner)
        assert entered.wait(DUE)
        assert task.cancel().join(DUE)
        assert seen == [True, True]  # closed, and the child had seen its stop

    def test_aclose_on_the_loop(self, rt: Runtime) -> None:
        """async with closes with aclose(), the loop running meanwhile."""
        entered = threading.Event()

        async def owner() -> bool:
            async with Scope(this_task()) as scope:
                child = scope.spawn(parked, entered)
                await rt_wait(entered)
            return child.alive()

        assert rt.spawn(owner).wait(DUE) is False

    def test_aclose_cancelled_once_still_waits_then_raises(self, rt: Runtime) -> None:
        """The owner's stop, a cancel, does not cut the close short: its tasks
        are waited for, then the cancel is raised."""
        stopped, release = threading.Event(), threading.Event()

        async def owner() -> list[bool]:
            scope = Scope(rt)
            task = scope.spawn(held_once_stopped, stopped, release)
            closing = asyncio.ensure_future(scope.aclose(DUE))
            await rt_wait(stopped)  # aclose() has cancelled it, and waits
            closing.cancel()
            for _ in range(3):  # Ample for the cancel to end it, were it cut short
                await asyncio.sleep(0)
            pending = not closing.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await closing
            return [pending, task.alive()]

        try:
            assert rt.spawn(owner).wait(DUE) == [True, False]
        finally:
            release.set()

    def test_aclose_cancelled_again_and_again_still_waits(self, rt: Runtime) -> None:
        """However often the owner is told to stop, its close waits for its
        tasks: none is killed, and the cancel is raised once they have ended."""
        stopped, release = threading.Event(), threading.Event()

        async def owner() -> list[bool]:
            scope = Scope(rt)
            task = scope.spawn(held_once_stopped, stopped, release)
            closing = asyncio.ensure_future(scope.aclose(DUE))
            await rt_wait(stopped)  # aclose() has cancelled it, and waits
            for _ in range(3):
                closing.cancel()
                await asyncio.sleep(0)
            pending = not closing.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await closing
            return [pending, task.lost, task.alive()]

        try:
            assert rt.spawn(owner).wait(DUE) == [True, False, False]
        finally:
            release.set()

    def test_a_stop_then_a_kill_during_the_close_kills_what_is_left(
        self, rt: Runtime
    ) -> None:
        """The owner's stop left the block and the close waits; its kill ends
        the wait and kills the task still running."""
        stopped, release = threading.Event(), threading.Event()
        child, owner = in_async_with(rt, held_once_stopped, stopped, release)
        try:
            owner.cancel()
            assert stopped.wait(DUE)  # only the close stops it: it has begun
            owner.kill()
            assert owner.join(DUE)
            assert child.lost
        finally:
            release.set()

    def test_a_kill_in_the_block_kills_with_no_wait(self, rt: Runtime) -> None:
        """Killed before the close began: it kills at once."""
        entered, release = threading.Event(), threading.Event()
        child, owner = in_async_with(rt, stubborn, entered, release)
        try:
            assert entered.wait(DUE)
            owner.kill()
            assert owner.join(DUE)
            assert child.lost
        finally:
            release.set()

    def test_a_stop_after_an_asyncio_cancel_is_still_a_stop(self, rt: Runtime) -> None:
        """A cancel from asyncio itself, as an outer timeout's, left the
        block: the owner's stop after it waits on, as any stop does."""
        stopped, release = threading.Event(), threading.Event()
        scope = Scope(rt)
        child = scope.spawn(held_once_stopped, stopped, release)

        async def owner() -> None:
            async with scope:
                asyncio.current_task().cancel()  # type: ignore[union-attr]
                await asyncio.sleep(0)  # raises it, as an expired timeout does

        async def noop() -> None:
            pass

        try:
            task = rt.spawn(owner)
            assert stopped.wait(DUE)  # the close has begun
            task.cancel()
            # The loop runs callbacks in order: the owner has taken its stop
            # once a task spawned after it has run
            rt.spawn(noop).wait(DUE)
            assert task.alive() and not child.lost  # still waiting
        finally:
            release.set()
        assert task.join(DUE)
        assert not child.lost

    def test_aclose_killed_with_no_cancel_before_kills_what_is_left(
        self, rt: Runtime
    ) -> None:
        """A kill is a kill as the first cancel the owner gets, too."""
        stopped, release = threading.Event(), threading.Event()
        scope = Scope(rt)
        child = scope.spawn(held_once_stopped, stopped, release)

        async def owner() -> None:
            await scope.aclose()

        try:
            task = rt.spawn(owner)
            assert stopped.wait(DUE)  # the close has begun
            task.kill()
            assert task.join(DUE)
            assert child.lost
        finally:
            release.set()

    def test_aclose_from_one_of_its_tasks_is_refused_once_all_are_stopped(
        self, rt: Runtime
    ) -> None:
        """A task cannot wait for itself: refused as close() refuses it, after
        every task, its own too, is cancelled."""
        scope = Scope(rt)
        (other,) = started(scope, 1)

        async def closes_its_own_scope() -> bool:
            return await scope.aclose()

        member = scope.spawn(closes_its_own_scope)
        with pytest.raises(RuntimeError, match="cannot wait for itself"):
            member.wait(DUE)
        assert other.wait(DUE) is True  # it saw its stop

    def test_a_scheduler_job_is_stopped_and_waited_for(self, rt: Runtime) -> None:
        scope = Scope(Scheduler(rt))
        entered: Chan[bool] = Chan(None)
        job = scope.spawn(parked_on, entered)
        assert entered.recv(DUE)
        assert scope.close(DUE)
        assert not job.alive()


async def rt_wait(event: threading.Event) -> None:
    """Await *event* from the loop, on a thread."""
    assert await asyncio.to_thread(event.wait, DUE)


def in_async_with(rt: Runtime, fn: Any, *args: Any) -> tuple[Task, Task]:
    """A scope with one task running *fn*, and its owner waiting inside
    ``async with``; returns the task and the owner. The task is spawned from
    here, on a scope with no owner: only the scope's close stops it."""
    scope = Scope(rt)
    child = scope.spawn(fn, *args)
    inside = threading.Event()

    async def owner() -> None:
        async with scope:
            inside.set()
            await asyncio.Event().wait()  # until cancelled

    task = rt.spawn(owner)
    assert inside.wait(DUE)
    return child, task


class WatchesTheEnd:
    """Spawns on *rt* and wakes, ahead of the scope, once the task is marked
    ended, recording whether *scope* still lists it."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.scope: Scope | None = None
        self.listed: list[bool] = []

    def spawn(self, fn: Any, *args: Any, **kwargs: Any) -> Task:
        task = self.rt.spawn(fn, *args, **kwargs)
        task._once_ended(self._seen(task))  # Private: before the scope's
        return task

    def _seen(self, task: Task) -> Any:
        return lambda: self.listed.append(
            self.scope is not None and task in self.scope.tasks
        )


def told(entered: threading.Event, stops: list[StopSignal]) -> bool:
    """parked(), leaving the task's stop in *stops* first."""
    stops.append(this_task().stop)
    return parked(entered)


def spawned_by_a_task_that_ended(rt: Runtime, scope: Scope) -> tuple[Task, StopSignal]:
    """A task spawned into *scope* by a task that has returned since, and the
    stop it runs with."""
    entered, stops = threading.Event(), list[StopSignal]()

    def helper() -> Task:
        task = scope.spawn(told, entered, stops)
        assert entered.wait(DUE)
        return task

    return rt.spawn(helper).wait(DUE), stops[0]


def an_owner(on: Spawner) -> tuple[Task, TaskContext]:
    """A task that runs until stopped, and its context."""
    contexts: Chan[TaskContext] = Chan(1)

    def owner() -> None:
        contexts.send(this_task())
        this_task().stop.wait(DUE)

    return on.spawn(owner), contexts.recv(DUE)


def cancels_seen(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The ids of the tasks cancelled from now on, in order."""
    seen: list[int] = []
    cancel = Task.cancel

    def recorded(task: Task) -> Task:
        seen.append(task.id)
        return cancel(task)

    monkeypatch.setattr(Task, "cancel", recorded)
    return seen


class TestOwner:
    """A stop of a scope's owner stops its tasks, whoever spawns them."""

    def test_a_scope_given_an_owner_stops_with_it(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        tasks = started(Scope(rt, owner=context), 2)
        owning.cancel()
        assert [task.wait(DUE) for task in tasks] == [True, True]

    def test_a_task_of_a_given_owner_is_not_its_spawning_tasks(
        self, rt: Runtime
    ) -> None:
        owning, context = an_owner(rt)
        task, its_stop = spawned_by_a_task_that_ended(rt, Scope(rt, owner=context))
        assert not its_stop.is_set()  # the task that spawned it has ended
        owning.cancel()
        assert task.wait(DUE) is True

    def test_a_spawn_once_the_owner_stopped_is_refused(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        scope = Scope(rt, owner=context)
        owning.cancel()
        entered = threading.Event()
        with pytest.raises(StoppedError, match="owner"):
            scope.spawn(parked, entered)
        assert not entered.is_set()

    def test_the_owners_stop_never_blocks_rt_io_on_a_spawn(self, rt: Runtime) -> None:
        """A spawn may wait for rt-io, as one in a process task's child does
        for its task id; the task it makes is stopped all the same."""
        owning, context = an_owner(rt)
        io_ran: list[bool] = []

        class WaitsForIO:
            def spawn(self, fn: Any, *args: Any, **kwargs: Any) -> Task:
                if fn is parked:
                    owning.cancel()  # the scope's reaction is posted to rt-io
                    passed = threading.Event()
                    rt._io.call_soon(passed.set)  # Private: behind it
                    io_ran.append(passed.wait(DUE))
                return rt.spawn(fn, *args, **kwargs)

        scope = Scope(WaitsForIO(), owner=context)
        entered, release = threading.Event(), threading.Event()
        # Runs throughout: a scope hears its owner's stop only while it has a task
        scope.spawn(stubborn, entered, release)
        try:
            assert entered.wait(DUE)
            late = scope.spawn(parked, threading.Event())
            assert io_ran == [True]
            assert late._t.stop.is_set()  # Private: spawn() cancelled it
        finally:
            release.set()

    def test_an_owner_made_by_hand_is_refused(self, rt: Runtime) -> None:
        """It belongs to no runtime that could hear its stop."""
        fake = TaskContext(1, "fake", rt.lg, StopSignal())
        with pytest.raises(RuntimeError, match="made by hand"):
            Scope(rt, owner=fake)

    @pytest.fixture
    def busy(self, rt: Runtime) -> Iterator[TaskContext]:
        """The context of a running task that does not wait on its own stop."""
        contexts: Chan[TaskContext] = Chan(1)
        release = threading.Event()

        def owner() -> None:
            contexts.send(this_task())
            release.wait(DUE)

        rt.spawn(owner)
        yield contexts.recv(DUE)
        release.set()

    def test_it_waits_on_its_owner_only_while_it_has_a_task(
        self, rt: Runtime, busy: TaskContext
    ) -> None:
        def waits() -> int:
            latest = busy.stop._latest  # Private: what a wait on the stop is in
            return 0 if latest is None else len(latest._waiters)

        scope = Scope(rt, owner=busy)
        assert waits() == 0
        first, second = started(scope, 2)
        assert waits() == 1
        assert first.cancel().join(DUE)
        assert waits() == 1
        assert second.cancel().join(DUE)
        # The scope drops a task just after its join returns: polled
        assert wait_until(lambda: waits() == 0, DUE)
        started(scope, 1)
        assert waits() == 1
        assert scope.close(DUE)
        assert wait_until(lambda: waits() == 0, DUE)

    def test_one_left_open_is_freed_once_its_tasks_have_ended(
        self, rt: Runtime, busy: TaskContext
    ) -> None:
        scope = Scope(rt, owner=busy)
        freed = weakref.ref(scope)
        assert scope.spawn(lambda: None).join(DUE)
        del scope

        def collected() -> bool:
            gc.collect()
            return freed() is None

        assert wait_until(collected, DUE)

    def test_on_this_task_a_task_is_the_owners_whoever_spawns_it(
        self, rt: Runtime
    ) -> None:
        scopes: Chan[Scope] = Chan(1)

        def owner() -> None:
            scopes.send(Scope(this_task()))
            this_task().stop.wait(DUE)

        owning = rt.spawn(owner)
        task, its_stop = spawned_by_a_task_that_ended(rt, scopes.recv(DUE))
        assert not its_stop.is_set()
        owning.cancel()
        assert task.wait(DUE) is True

    def test_an_owner_that_ends_stops_its_tasks(self, rt: Runtime) -> None:
        entered = threading.Event()

        def owner() -> Task:
            task = Scope(this_task()).spawn(parked, entered)
            assert entered.wait(DUE)
            return task  # the scope is left open

        assert rt.spawn(owner).wait(DUE).wait(DUE) is True

    def test_this_task_takes_no_other_owner(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)

        def spawner() -> None:
            with pytest.raises(ValueError, match="no other owner"):
                Scope(this_task(), owner=context)
            with pytest.raises(ValueError, match="no other owner"):
                Scope(Pool(this_task(), 1), owner=context)
            Scope(this_task(), owner=this_task())  # its own: no other

        rt.spawn(spawner).wait(DUE)
        owning.cancel()

    def test_a_nested_scope_takes_no_owner(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        outer = Scope(rt)
        for spawner in (outer, Pool(outer, 1), After(outer, Promise())):
            with pytest.raises(ValueError, match="no other owner"):
                Scope(spawner, owner=context)
        owning.cancel()

    def test_an_owner_is_the_parent_where_the_spawner_gives_none(
        self, rt: Runtime
    ) -> None:
        owning, context = an_owner(rt)
        entered = threading.Event()
        task = Scope(Pool(rt, 1), owner=context).spawn(parked, entered)
        assert entered.wait(DUE)
        owning.cancel()
        assert task.wait(DUE) is True

    def test_a_lost_owners_tasks_are_told(self, rt: Runtime) -> None:
        entered, release = threading.Event(), threading.Event()
        tasks: Chan[Task] = Chan(1)

        def deaf_owner() -> None:
            tasks.send(Scope(this_task()).spawn(parked, entered))
            release.wait(DUE)

        owning = rt.spawn(deaf_owner)
        try:
            task = tasks.recv(DUE)
            assert entered.wait(DUE)
            assert owning.kill().lost
            assert task.wait(DUE) is True
        finally:
            release.set()

    def test_a_scheduler_job_stops_with_the_given_owner(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        entered: Chan[bool] = Chan(None)
        job = Scope(Scheduler(rt), owner=context).spawn(parked_on, entered)
        assert entered.recv(DUE)
        owning.cancel()
        assert job.wait(DUE) is True  # it saw its stop


def chain(spawned: Chan[Task], depth: int) -> bool:
    """Spawn this again through this_task(), *depth* tasks down, each sent on
    *spawned*; then wait for the task's stop."""
    if depth:
        spawned.send(this_task().spawn(chain, spawned, depth - 1))
    return this_task().stop.wait(DUE)


def chained_in_a_child() -> bool:
    """In a process task: True if a scope there keeps what its task spawns,
    and ends it."""
    spawned: Chan[Task] = Chan(None)
    with Scope(this_task()) as scope:
        tasks = (scope.spawn(chain, spawned, 1), spawned.recv(DUE))
        kept = scope.tasks == tasks
    return kept and not any(task.alive() for task in tasks)


async def achained_in_a_child() -> bool:
    return await asyncio.to_thread(chained_in_a_child)


class TestMembers:
    """What a scope's task spawns through this_task() is in the scope too."""

    def test_at_any_depth(self, rt: Runtime) -> None:
        scope, spawned = Scope(rt, name="member"), Chan[Task](None)
        top = scope.spawn(chain, spawned, 2)
        tasks = {top, spawned.recv(DUE), spawned.recv(DUE)}  # sent in any order
        assert set(scope.tasks) == tasks
        assert [task.name for task in tasks] == ["member"] * 3
        assert scope.close(DUE)
        assert not any(task.alive() for task in tasks)

    def test_a_tasks_cancel_leaves_what_it_spawned(self, rt: Runtime) -> None:
        scope, spawned = Scope(rt), Chan[Task](None)
        top = scope.spawn(chain, spawned, 1)
        below = spawned.recv(DUE)
        assert top.cancel().wait(DUE) is True
        assert scope.tasks == (below,)
        assert scope.close(DUE)

    @pytest.mark.parametrize("on", [lambda rt: rt, lambda rt: Pool(rt, 1)])
    def test_one_spawned_on_the_runtime_is_not(self, rt: Runtime, on: Any) -> None:
        scope, entered = Scope(rt), threading.Event()
        task = scope.spawn(lambda: on(rt).spawn(parked, entered)).wait(DUE)
        assert entered.wait(DUE)
        assert scope.close(DUE)
        assert task.alive()
        assert task.cancel().wait(DUE) is True

    def test_once_the_scope_is_closed_a_spawn_is_refused(self, rt: Runtime) -> None:
        scope, entered, go = Scope(rt), threading.Event(), threading.Event()

        def spawns_late() -> None:
            stubborn(entered, go)
            this_task().spawn(fails)

        task = scope.spawn(spawns_late)
        assert entered.wait(DUE)
        assert not scope.close(0)
        go.set()
        with pytest.raises(RuntimeError, match="closed"):
            task.wait(DUE)

    @pytest.mark.parametrize("call", [chained_in_a_child, achained_in_a_child])
    def test_in_a_process_task(self, rt: Runtime, call: Any) -> None:
        assert rt.spawn(call, target=Target.ISOLATED).wait(DUE) is True


class TestNested:
    """A scope on another, or on this_task() in a task of another."""

    @pytest.mark.parametrize("on_this_task", [False, True])
    def test_it_ends_with_the_outer(self, rt: Runtime, on_this_task: bool) -> None:
        outer, spawned = Scope(rt), Chan[Task](None)
        _, context = an_owner(outer)
        inner = Scope(context if on_this_task else outer)
        tasks = (inner.spawn(chain, spawned, 1), spawned.recv(DUE))
        assert inner.tasks == tasks
        assert set(tasks) < set(outer.tasks)
        assert outer.close(DUE)
        assert not any(task.alive() for task in tasks)
        with pytest.raises((RuntimeError, StoppedError)):
            inner.spawn(fails)

    def test_its_close_leaves_the_outers_tasks(self, rt: Runtime) -> None:
        outer = Scope(rt)
        inner = Scope(outer)
        (mine,) = started(outer, 1)
        started(inner, 1)
        assert inner.close(DUE)
        assert outer.tasks == (mine,)
        assert outer.close(DUE)


class TestPool:
    """A Pool in front of a scope, or below it: at most so many of its tasks
    run, the rest pending; close() stops them all."""

    @pytest.mark.parametrize("below", [False, True], ids=["in front", "below"])
    def test_close_ends_a_pending_task_too(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch, below: bool
    ) -> None:
        """The pending task is cancelled first: the running one, ending,
        frees no slot for it to launch on."""
        scope = Scope(Pool(rt, 1)) if below else Scope(rt)
        spawner = scope if below else Pool(scope, 1)
        entered, called = threading.Event(), threading.Event()
        task = spawner.spawn(parked, entered)
        assert entered.wait(DUE)
        late = spawner.spawn(called.set)
        assert scope.tasks == (task, late)
        cancelled = cancels_seen(monkeypatch)
        # Cancelled, the pending task ends at once
        assert scope.close(DUE)
        assert cancelled == [late.id, task.id]
        assert task.wait(0) is True
        with pytest.raises(StoppedError):
            late.wait(0)
        assert not called.is_set()

    def test_an_owners_stop_ends_a_pending_task_first(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owning, context = an_owner(rt)
        scope = Scope(Pool(rt, 1), owner=context)
        entered, called = threading.Event(), threading.Event()
        task = scope.spawn(parked, entered)
        assert entered.wait(DUE)
        late = scope.spawn(called.set)
        cancelled = cancels_seen(monkeypatch)
        owning.cancel()
        assert task.wait(DUE) is True
        with pytest.raises(StoppedError):
            late.wait(DUE)
        assert [i for i in cancelled if i != owning.id] == [late.id, task.id]
        assert not called.is_set()

    def test_on_a_pool_on_a_scheduler_close_ends_a_pending_job(
        self, rt: Runtime
    ) -> None:
        """rt <- scheduler <- pool <- scope: the pending job is the scope's as it
        is spawned, never reaches a worker, and ends as the close cancels it."""
        scope = Scope(Pool(Scheduler(rt), 1))
        entered: Chan[bool] = Chan(None)
        job = scope.spawn(parked_on, entered)
        assert entered.recv(DUE)
        late = scope.spawn(fails)
        with pytest.raises(TimeoutError):
            late.wait_accepted(0)  # pending: no worker has it
        assert scope.tasks == (job, late)
        assert scope.close(DUE)
        assert job.wait(0) is True
        with pytest.raises(StoppedError):
            late.wait(0)

    def test_what_its_tasks_spawn_takes_no_slot_of_the_pool_below(
        self, rt: Runtime
    ) -> None:
        """The pool bounds what is handed to it: the scope's tasks, not what
        those spawn, which is in the scope all the same. Both holding a slot,
        each parent's child runs."""
        both = threading.Barrier(2)

        def parent() -> tuple[bool, bool]:
            both.wait(DUE)
            checked = threading.Event()
            child = this_task().spawn(checked.wait, DUE)
            held = child in scope.tasks  # running until checked
            checked.set()
            return held, child.wait(DUE)

        scope = Scope(Pool(rt, 2))
        parents = [scope.spawn(parent) for _ in range(2)]
        assert [p.wait(DUE) for p in parents] == [(True, True), (True, True)]
        assert scope.close(DUE)

    def test_one_of_its_tasks_spawning_on_it_by_name_goes_through_the_pool(
        self, rt: Runtime
    ) -> None:
        """scope.spawn() hands the task to the scope, from anywhere: its one
        slot held by the caller, the task is pending."""

        def parent() -> bool:
            child = scope.spawn(int, 1)
            try:
                child.wait_accepted(0)
            except TimeoutError:
                return True
            return False

        scope = Scope(Pool(rt, 1))
        assert scope.spawn(parent).wait(DUE) is True
        assert scope.close(DUE)

    @pytest.mark.parametrize(
        "nest",
        [
            lambda: Scope(this_task(), timeout=0),
            lambda: Scope(Pool(this_task(), 1), timeout=0),
            lambda: Scope(Scope(this_task()), timeout=0),
        ],
        ids=["scope", "scope-on-pool", "scope-on-scope"],
    )
    def test_a_scope_on_this_task_in_one_of_its_tasks_takes_no_slot(
        self, rt: Runtime, nest: Callable[[], Scope]
    ) -> None:
        """A scope made on this_task() in one of its tasks spawns as
        this_task() does: its one slot held by the parent, the child runs,
        and is in the outer scope too."""

        def parent() -> tuple[bool, bool]:
            with nest() as inner:
                checked = threading.Event()
                child = inner.spawn(checked.wait, DUE)
                held = child in scope.tasks  # running until checked
                checked.set()
                return held, child.wait(DUE)

        scope = Scope(Pool(rt, 1))
        assert scope.spawn(parent).wait(DUE) == (True, True)
        assert scope.close(DUE)

    def test_what_its_tasks_spawn_takes_no_slot_of_any_pool_below(
        self, rt: Runtime
    ) -> None:
        """Through a pool in front of a scope on a pool: the parent holds a slot
        of each, the child takes neither, and is in both scopes."""

        def parent() -> tuple[bool, bool]:
            checked = threading.Event()
            child = this_task().spawn(checked.wait, DUE)
            held = child in outer.tasks and child in inner.tasks
            checked.set()
            return held, child.wait(DUE)

        inner = Scope(Pool(rt, 1))
        outer = Scope(Pool(inner, 1))
        assert outer.spawn(parent).wait(DUE) == (True, True)
        assert outer.close(DUE)
        assert inner.close(DUE)

    def test_one_pool_bounds_several_scopes_each_owning_its_tasks(
        self, rt: Runtime
    ) -> None:
        pool = Pool(rt, 1)
        one, other = Scope(pool), Scope(pool)
        entered, later = threading.Event(), threading.Event()
        first = one.spawn(parked, entered)
        assert entered.wait(DUE)
        second = other.spawn(parked, later)
        assert one.tasks == (first,) and other.tasks == (second,)
        assert not later.is_set()  # pending: the one slot is the first's
        assert one.close(DUE)  # its task ends: the slot launches the second
        assert later.wait(DUE)
        assert other.close(DUE)

    def test_its_close_ends_a_pending_task_while_another_scope_holds_the_slot(
        self, rt: Runtime
    ) -> None:
        """The close cancels the pending task, which ends at once: it does not
        wait for the other scope's task to give the slot back."""
        pool = Pool(rt, 1)
        one, other = Scope(pool), Scope(pool)
        entered = threading.Event()
        holder = other.spawn(parked, entered)
        assert entered.wait(DUE)
        called = threading.Event()
        late = one.spawn(called.set)
        assert one.close(0)
        assert holder.alive()
        with pytest.raises(StoppedError):
            late.wait(0)
        assert other.close(DUE)
        assert not called.is_set()


class TestTasks:
    def test_a_failure_stays_with_its_task(self, rt: Runtime) -> None:
        """The others run on; the failed one raises its error to a wait."""
        scope = Scope(rt)
        (other,) = started(scope, 1)
        failed = scope.spawn(fails)
        assert failed.join(DUE)
        assert other.alive()
        with pytest.raises(ValueError, match="boom"):
            failed.wait(0)
        assert scope.close(DUE)

    def test_an_ended_task_is_dropped(self, rt: Runtime) -> None:
        """tasks lists those still running only."""
        scope = Scope(rt)
        (running,) = started(scope, 1)
        ended = scope.spawn(fails)
        assert ended.join(DUE)
        assert scope.tasks == (running,)
        assert scope.close(DUE)

    def test_a_task_is_found_by_its_id(self, rt: Runtime) -> None:
        """Its own, and a nested scope's; None for an id it does not hold."""
        scope = Scope(rt)
        (own,) = started(scope, 1)
        (nested,) = started(Scope(scope), 1)
        assert scope.task(own.id) is own
        assert scope.task(nested.id) is nested
        assert scope.task(-1) is None
        assert scope.close(DUE)

    def test_an_ended_task_is_found_no_more(self, rt: Runtime) -> None:
        """As tasks lists it no more."""
        scope = Scope(rt)
        ended = scope.spawn(fails)
        assert ended.join(DUE)
        assert scope.task(ended.id) is None
        assert scope.close(DUE)

    def test_done_is_passed_to_the_spawner(self, rt: Runtime) -> None:
        """The task's end goes to *done*; close() waits for it all the same."""
        scope = Scope(rt)
        done: Chan[TaskDone] = Chan(None)
        entered = threading.Event()
        task = scope.spawn(parked, entered, name="parked", done=done)
        assert entered.wait(DUE)
        assert scope.close(DUE)
        end = done.recv(DUE)
        assert (end.task_id, end.name, end.result) == (task.id, "parked", True)

    def test_a_task_is_dropped_only_once_marked_ended(self, rt: Runtime) -> None:
        """Its end hooks run before it is marked ended: a close in between
        still finds and joins it, so none is left alive after close()."""
        scope = Scope(rt)
        (task,) = started(scope, 1)
        in_scope: list[bool] = []
        task._when_ended(lambda: in_scope.append(task in scope.tasks))  # Private
        assert scope.close(DUE)
        assert in_scope == [True]
        assert scope.tasks == ()

    def test_a_task_marked_ended_is_no_longer_listed(self, rt: Runtime) -> None:
        """Between its mark and the scope's own wake, an ended task is not
        among the tasks still running."""
        spawner = WatchesTheEnd(rt)
        scope = spawner.scope = Scope(spawner)
        (task,) = started(scope, 1)
        assert scope.close(DUE)
        assert spawner.listed == [False]

    def test_no_task_outlives_a_close_that_races_its_spawn(self, rt: Runtime) -> None:
        """Each spawn either is refused or its task is waited for by close()."""
        for _ in range(ROUNDS):
            scope = Scope(rt)
            spawned: list[Task] = []

            def spawn_until_refused() -> None:
                while True:
                    try:
                        spawned.append(scope.spawn(parked, threading.Event()))
                    except RuntimeError:
                        return

            spawner = threading.Thread(target=spawn_until_refused)
            spawner.start()
            assert scope.close(DUE)
            spawner.join(DUE)
            assert not spawner.is_alive()
            assert not any(task.alive() for task in spawned)


class Job(Task):
    """A task with a field of its own."""

    label: str = ""


class Other(Task):
    """A second class, for a scope beside a Job one."""


def identity(value: Any) -> Any:
    return value


def stays() -> bool:
    """Wait for the task's stop; True if it came."""
    return this_task().stop.wait(DUE)


def asks_the_main_runtime() -> str:
    """In a process task: spawn one more through the main runtime; the class of
    the handle the child gets."""
    return type(this_task().spawn(stays, target=Target.ISOLATED)).__name__


def joins_the_main_scope(names: Chan[str]) -> bool:
    """In a worker process: spawn one LOCAL, which the main process's scope
    holds too; send the class of the worker's handle, then wait for the stop."""
    names.send(type(this_task().spawn(stays, target=Target.LOCAL)).__name__)
    return this_task().stop.wait(DUE)


async def ajoins_the_main_scope(names: Chan[str]) -> bool:
    """joins_the_main_scope(), as an async call."""
    task = this_task().spawn(stays, target=Target.LOCAL)
    await names.asend(type(task).__name__)
    return await this_task().stop.stopped(DUE)


def spawns_each_target(seen: Chan[tuple[str, str | None]]) -> None:
    """In another process: spawn one of each target, in target order; send the
    class of each handle, and the label a Job reads there."""
    for target in (Target.LOCAL, Target.SCHED, Target.ISOLATED):
        task = this_task().spawn(identity, 1, target=target)
        seen.send((type(task).__name__, getattr(task, "label", None)))
        task.wait(DUE)


def needs_a_local_class() -> type[Task]:
    """A Task subclass that a child process cannot import."""

    class Local(Task):
        pass

    return Local


# Scopes through which a task of a Job scope is spawned, built on that scope
SHAPES: dict[str, Callable[[Scope[Job]], Scope[Any]]] = {
    "typed": lambda outer: outer,
    "untyped, nested": lambda outer: Scope(outer),
    "untyped, on a pool": lambda outer: Scope(Pool(outer, 2)),
    "typed, on a pool": lambda outer: Scope(Pool(outer, 2), task_type=Other),
    "untyped, on two pools": lambda outer: Scope(Pool(Pool(outer, 2), 2)),
    "untyped, nested, on a pool": lambda outer: Scope(Scope(Pool(outer, 2))),
}


def local_scope_classes() -> tuple[str, str]:
    """In a task of a scope: the class of what an untyped scope made here
    spawns, directly on this_task(), and through a pool on it."""
    with Scope(this_task(), timeout=DUE) as direct:
        on_it = type(direct.spawn(identity, 1, target=Target.LOCAL)).__name__
    with Scope(Pool(this_task(), 2), timeout=DUE) as pooled:
        through = type(pooled.spawn(identity, 1, target=Target.LOCAL)).__name__
    return on_it, through


def holds_one_through_a_local_scope(
    pooled: bool, ids: Chan[tuple[int, str | None]]
) -> bool:
    """In a task of a scope: spawn one LOCAL through an untyped scope made
    here, directly on this_task() or through a pool on it; send its id and
    name, then wait for the stop."""
    on: Any = Pool(this_task(), 2) if pooled else this_task()
    task = Scope(on).spawn(stays, target=Target.LOCAL)
    ids.send((task.id, task.name))
    return this_task().stop.wait(DUE)


def made_in_a_grandchild(target: Target) -> str:
    """In a task of a scope: through an untyped scope made here, run one in
    another process; the class of what that one spawns there."""
    with Scope(this_task(), timeout=DUE) as scope:
        return str(scope.spawn(made_through_its_task, target=target).wait(DUE))


def made_through_its_task() -> str:
    return type(this_task().spawn(identity, 1, target=Target.LOCAL)).__name__


def refuses_a_local_class() -> str:
    """In a task of a scope: the error a spawn through a scope made here of a
    class that does not pickle raises."""
    scope = Scope(this_task(), task_type=needs_a_local_class())
    try:
        scope.spawn(identity, 1, target=Target.LOCAL)
    except TypeError as e:
        return str(e)
    return "spawned"


def made_through_this_task(pooled: bool) -> tuple[str, str]:
    """In a task of a scope: the class a scope on this_task() makes, and the
    one it says it makes."""
    on: Any = Pool(this_task(), 2) if pooled else this_task()
    with Scope(on, timeout=DUE) as scope:
        task = scope.spawn(identity, 1)
        return type(task).__name__, scope._made_class().__name__


@pytest.fixture
def ghost(monkeypatch: pytest.MonkeyPatch) -> type[Task]:
    """A Task subclass at module level in this process alone, as one defined
    under a __main__ guard is: it pickles here, a child cannot import it."""
    made = type("Ghost", (Task,), {"__module__": __name__})
    monkeypatch.setattr(sys.modules[__name__], "Ghost", made, raising=False)
    return made


async def waits_for(go: Chan[bool]) -> int:
    """Wait until told to go, then return 42: on the worker's async lane, so
    its sync slot stays free."""
    await go.arecv(DUE)
    return 42


def tries_a_spawn(seen: Chan[str]) -> int:
    """Spawn one LOCAL through this_task(); send the error it raised, if any."""
    try:
        this_task().spawn(identity, 1, target=Target.LOCAL)
    except TypeError as e:
        seen.send(str(e))
    else:
        seen.send("spawned")
    return 7


class TestTaskType:
    """A scope whose tasks are of a Task subclass: the object spawn() returns
    is the one the scope holds."""

    def test_spawn_gives_the_task_as_the_class_the_scope_holds(
        self, rt: Runtime
    ) -> None:
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            (job,) = started(scope, 1)
            job.label = "frame"
            assert type(job) is Job
            (held,) = scope.tasks
            assert held is job and held.label == "frame"
        assert job.wait(0) is True

    def test_a_task_spawned_through_this_task_has_the_class_defaults(
        self, rt: Runtime
    ) -> None:
        """No caller sets its fields: they read as the class gives them."""
        spawned = Chan[Task](None)
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            scope.spawn(chain, spawned, 1)
            child = spawned.recv(DUE)
            assert type(child) is Job
            assert child.label == ""

    def test_a_childs_handle_is_of_the_class_the_scope_holds(self, rt: Runtime) -> None:
        """A process task's child asks the main runtime: the scope there holds
        the task as its class, and the child's own handle is of it too."""
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            asker = scope.spawn(asks_the_main_runtime, target=Target.ISOLATED)
            assert asker.wait(DUE) == "Job"
            (asked,) = scope.tasks  # the asker has ended
            assert type(asked) is Job
            assert asked.label == ""

    def test_a_task_a_worker_spawns_locally_is_held_as_the_class(
        self, rt: Runtime
    ) -> None:
        """Run in the worker, and joined to the scope here: held as its class,
        and the worker's own handle is of it too."""
        names = Chan[str](None)
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.PROCESS)
        with Scope(sched, task_type=Job, timeout=DUE) as scope:
            asker = scope.spawn(joins_the_main_scope, names)
            assert names.recv(DUE) == "Job"
            assert wait_until(lambda: len(scope.tasks) == 2, DUE)
            (joined,) = [task for task in scope.tasks if task != asker]
            assert type(joined) is Job
            assert joined.label == ""

    @pytest.mark.parametrize("where", ["worker", "process task"])
    def test_in_another_process_each_target_gives_the_class(
        self, spawning_rt: Runtime, where: str
    ) -> None:
        """What a task of the scope spawns there is in the scope too, and of
        the class, its fields at their defaults."""
        seen = Chan[tuple[str, str | None]](None)
        target = Target.SCHED if where == "worker" else Target.ISOLATED
        with Scope(spawning_rt, task_type=Job, timeout=DUE) as scope:
            asker = scope.spawn(spawns_each_target, seen, target=target)
            got = [seen.recv(DUE) for _ in range(3)]
            assert asker.join(DUE)
        assert got == [("Job", "")] * 3

    @pytest.mark.parametrize("call", [joins_the_main_scope, ajoins_the_main_scope])
    def test_a_task_a_process_task_spawns_locally_is_held_as_the_class(
        self, rt: Runtime, call: Any
    ) -> None:
        """Run in the process task's child, and joined to the scope here."""
        names = Chan[str](None)
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            asker = scope.spawn(call, names, target=Target.ISOLATED)
            assert names.recv(DUE) == "Job"
            assert wait_until(lambda: len(scope.tasks) == 2, DUE)
            (joined,) = [task for task in scope.tasks if task != asker]
            assert type(joined) is Job

    def test_a_schedulers_own_tasks_are_not_in_its_scope(self, rt: Runtime) -> None:
        """Its process and its workers spawn tasks of their own, LOCAL: of the
        scheduler, the scope holds its task alone."""
        policy = SchedulerPolicy(min_workers=1, max_workers=1)
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            sched = Scheduler(rt, policy, scope=scope, kind=TaskKind.PROCESS)
            assert sched.spawn(identity, 7).wait(DUE) == 7
            assert scope.tasks == (sched,)

    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_local_class_is_refused_for_a_task_in_another_process(
        self, spawning_rt: Runtime, target: Target
    ) -> None:
        local = needs_a_local_class()
        with Scope(spawning_rt, task_type=local, timeout=DUE) as scope:
            with pytest.raises(TypeError, match="define it at module level"):
                scope.spawn(identity, 1, target=target)
            assert not scope.tasks

    def test_a_class_a_worker_cannot_import_fails_only_the_spawn_there(
        self, rt: Runtime, ghost: type[Task]
    ) -> None:
        """The worker, and a job of it in no scope, run on."""
        go, seen = Chan[bool](None), Chan[str](None)
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        bystander = sched.spawn(waits_for, go)
        with Scope(sched, task_type=ghost, timeout=DUE) as scope:
            assert scope.spawn(tries_a_spawn, seen).wait(DUE) == 7
            error = seen.recv(DUE)
            assert "Ghost cannot be imported" in error and "__main__" in error
        go.send(True)
        assert bystander.wait(DUE) == 42

    def test_a_class_a_process_task_cannot_import_fails_only_the_spawn_there(
        self, rt: Runtime, ghost: type[Task]
    ) -> None:
        seen = Chan[str](None)
        with Scope(rt, task_type=ghost, timeout=DUE) as scope:
            task = scope.spawn(tries_a_spawn, seen, target=Target.ISOLATED)
            assert task.wait(DUE) == 7
            error = seen.recv(DUE)
            assert "Ghost cannot be imported" in error and "__main__" in error

    @pytest.mark.parametrize("shape", list(SHAPES))
    def test_the_class_a_child_gets_is_the_one_a_spawn_makes(
        self, rt: Runtime, shape: str
    ) -> None:
        with Scope(rt, task_type=Job, timeout=DUE) as outer:
            scope = SHAPES[shape](outer)
            task = scope.spawn(identity, 1)
            assert type(task) is scope._made_class()
            assert task.wait(DUE) == 1

    @pytest.mark.parametrize("pooled", [False, True])
    def test_the_class_a_child_gets_through_this_task(
        self, rt: Runtime, pooled: bool
    ) -> None:
        with Scope(rt, task_type=Job, timeout=DUE) as outer:
            made, said = outer.spawn(made_through_this_task, pooled).wait(DUE)
            assert made == said

    @pytest.mark.parametrize("where", ["here", "worker", "process task"])
    def test_a_scope_made_in_a_task_gives_the_class_it_makes(
        self, spawning_rt: Runtime, where: str
    ) -> None:
        """Nested directly, its own; through a pool, the outer scope's: in
        every process, as in this one."""
        targets = {"here": Target.LOCAL, "worker": Target.SCHED}
        target = targets.get(where, Target.ISOLATED)
        with Scope(spawning_rt, task_type=Job, timeout=DUE) as scope:
            task = scope.spawn(local_scope_classes, target=target)
            assert task.wait(DUE) == ("Task", "Job")

    @pytest.mark.parametrize("pooled", [False, True], ids=["nested", "on a pool"])
    @pytest.mark.parametrize("where", ["worker", "process task"])
    def test_a_scope_made_in_a_child_is_held_here_as_it_makes(
        self, spawning_rt: Runtime, where: str, pooled: bool
    ) -> None:
        """The scope here holds what the child's scope spawns as an object of
        the class that scope makes, named as it names it: as a scope made here
        would."""
        ids = Chan[tuple[int, str | None]](None)
        target = Target.SCHED if where == "worker" else Target.ISOLATED
        with Scope(spawning_rt, name="outer", task_type=Job, timeout=DUE) as scope:
            scope.spawn(holds_one_through_a_local_scope, pooled, ids, target=target)
            task_id, name = ids.recv(DUE)
            assert wait_until(lambda: scope.task(task_id) is not None, DUE)
            held = scope.task(task_id)
            assert held is not None
            assert type(held) is (Job if pooled else Task)
            assert name == held.name == "outer"

    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_scope_made_in_a_child_is_the_scope_of_its_other_processes(
        self, spawning_rt: Runtime, target: Target
    ) -> None:
        """A task run in another process through it spawns as in that scope."""
        with Scope(spawning_rt, task_type=Job, timeout=DUE) as scope:
            task = scope.spawn(made_in_a_grandchild, target, target=Target.ISOLATED)
            assert task.wait(DUE) == "Task"

    def test_a_scope_made_in_a_child_takes_no_class_that_cannot_be_sent(
        self, rt: Runtime
    ) -> None:
        """The main process holds its tasks too: their class goes there."""
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            task = scope.spawn(refuses_a_local_class, target=Target.ISOLATED)
            assert "Local cannot be sent" in task.wait(DUE)

    def test_a_local_class_is_taken_for_a_task_here(self, rt: Runtime) -> None:
        local = needs_a_local_class()
        with Scope(rt, task_type=local, timeout=DUE) as scope:
            task = scope.spawn(identity, 1, target=Target.LOCAL)
            assert type(task) is local
            assert task.wait(DUE) == 1

    def test_a_local_class_is_refused_by_a_scheduler(self, rt: Runtime) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        scope = Scope(sched, task_type=needs_a_local_class(), timeout=DUE)
        with scope, pytest.raises(TypeError, match="define it at module level"):
            scope.spawn(identity, 1)

    def test_an_outer_scope_holds_the_inner_ones_object(self, rt: Runtime) -> None:
        with Scope(rt, timeout=DUE) as outer:
            inner = Scope(outer, task_type=Job)
            (job,) = started(inner, 1)
            (held,) = outer.tasks
            assert held is job

    def test_through_a_pool_each_scope_holds_an_object_of_its_own(
        self, rt: Runtime
    ) -> None:
        with Scope(rt, task_type=Job, timeout=DUE) as outer:
            inner = Scope(Pool(outer, 4), task_type=Other)
            (other,) = started(inner, 1)
            (held,) = inner.tasks
            (outers,) = outer.tasks
            assert type(other) is Other and held is other
            assert type(outers) is Job and outers == other and outers is not other

    def test_through_a_pool_an_untyped_scope_holds_the_outer_ones_object(
        self, rt: Runtime
    ) -> None:
        with Scope(rt, task_type=Job, timeout=DUE) as outer:
            inner = Scope(Pool(outer, 4))
            (job,) = started(inner, 1)
            (held,) = inner.tasks
            (outers,) = outer.tasks
            assert type(job) is Job and held is job and outers is job

    def test_a_pool_in_front_gives_the_class(self, rt: Runtime) -> None:
        with Scope(rt, task_type=Job, timeout=DUE) as scope:
            job = Pool(scope, 1).spawn(identity, 7)
            assert type(job) is Job
            assert job.wait(DUE) == 7

    def test_a_schedulers_task_is_of_the_class(self, rt: Runtime) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        with Scope(sched, task_type=Job, timeout=DUE) as scope:
            job = scope.spawn(identity, 7)
            assert type(job) is Job
            assert job.wait(DUE) == 7


def test_a_task_stopped_by_close_returns_its_result(rt: Runtime) -> None:
    """A task that returns on its stop gives its result; one cancelled on the
    loop raises StoppedError."""
    scope = Scope(rt)
    (task,) = started(scope, 1)
    scope.close(DUE)
    assert task.wait(0) is True

    async def forever() -> None:
        await asyncio.Event().wait()

    scope = Scope(rt)
    looped = scope.spawn(forever)
    scope.close(DUE)
    with pytest.raises(StoppedError):
        looped.wait(0)
