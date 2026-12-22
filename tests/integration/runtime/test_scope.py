# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks stopped together. cancel() stops those still running and
join() waits for each; a failure stays with its task; ended tasks are dropped."""

from __future__ import annotations

import asyncio
import functools
import gc
import os
import sys
import threading
import weakref
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

import pytest

from appinfra.runtime import (
    After,
    Chan,
    Group,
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
from appinfra.runtime.core.base import _Runtime
from appinfra.runtime.core.task import _Task
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# Rounds a race test runs, each trying the interleaving anew
ROUNDS = 200

T = TypeVar("T", bound=Task)


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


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


def started(on: Spawner, scope: Scope[T], n: int) -> list[T]:
    """Spawn *n* parked tasks on *on* in *scope*, each running once this returns."""
    events = [threading.Event() for _ in range(n)]
    tasks = [on.spawn(parked, event, scope=scope) for event in events]
    assert all(event.wait(DUE) for event in events)
    return tasks


class TestCancelJoin:
    def test_cancel_join_stops_every_task_and_waits_for_each(self, rt: Runtime) -> None:
        scope = Scope(rt)
        tasks = started(rt, scope, 3)
        assert scope.cancel().join(DUE)
        assert [task.wait(0) for task in tasks] == [True, True, True]  # each stopped

    def test_a_spawn_once_cancelled_is_refused(self, rt: Runtime) -> None:
        scope = Scope(rt)
        scope.cancel()
        with pytest.raises(StoppedError, match="scope was cancelled"):
            rt.spawn(fails, scope=scope)

    def test_join_gives_up_at_its_timeout(self, rt: Runtime) -> None:
        """A task deaf to its stop is still running: False, and listed."""
        scope = Scope(rt)
        entered, release = threading.Event(), threading.Event()
        task = rt.spawn(stubborn, entered, release, scope=scope)
        assert entered.wait(DUE)
        assert not scope.cancel().join(0)
        assert scope.tasks == (task,)
        release.set()
        assert scope.cancel().join(DUE)
        assert scope.tasks == ()

    def test_leaving_the_with_block_cancels_and_waits(self, rt: Runtime) -> None:
        with Scope(rt) as scope:
            tasks = started(rt, scope, 2)
        assert not any(task.alive() for task in tasks)

    def test_a_cancel_kills_what_ignores_its_stop_past_its_deadline(
        self, rt: Runtime
    ) -> None:
        """A thread deaf to its stop is lost at the cancel's deadline: leaving
        the block waits for that, and the scope keeps nothing."""
        entered, release = threading.Event(), threading.Event()
        with Scope(rt) as scope:
            task = rt.spawn(stubborn, entered, release, scope=scope)
            assert entered.wait(DUE)
            scope.cancel(0)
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
        with Scope(rt) as scope:
            rt.spawn(stubborn, entered, release, scope=scope)
            assert entered.wait(DUE)
            scope.kill()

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

    def test_async_with_waits_for_what_its_cancel_kills(self, rt: Runtime) -> None:
        entered, release = threading.Event(), threading.Event()

        async def owner() -> Task:
            async with Scope(rt) as scope:
                task = rt.spawn(stubborn, entered, release, scope=scope)
                await rt_wait(entered)
                scope.cancel(0)
            assert scope.tasks == ()
            return task

        task = rt.spawn(owner).wait(DUE)
        try:
            assert task.lost
        finally:
            release.set()
        assert task.join(DUE)

    def test_join_on_the_loop_with_nothing_running_returns(self, rt: Runtime) -> None:
        """Nothing to wait for: the loop is no reason to refuse."""
        scope = Scope(rt)
        ended = rt.spawn(fails, scope=scope)
        assert ended.join(DUE)

        async def owner() -> bool:
            return scope.cancel().join()

        assert rt.spawn(owner).wait(DUE) is True

    def test_join_on_the_loop_is_refused(self, rt: Runtime) -> None:
        """A task still running: refused, naming ajoin(); the cancel before it
        has come."""
        scope = Scope(rt)
        entered, release = threading.Event(), threading.Event()
        task = rt.spawn(stopped_then_held, entered, release, scope=scope)
        assert entered.wait(DUE)

        async def owner() -> bool:
            return scope.cancel().join()

        try:
            with pytest.raises(RuntimeError, match=r"join\(\) .* await ajoin\(\)"):
                rt.spawn(owner).wait(DUE)
        finally:
            release.set()
        assert task.wait(DUE) is True  # it saw its stop

    def test_join_waits_once_the_owner_is_cancelled(self, rt: Runtime) -> None:
        """The owner's cancel reaches the tasks; its join, after that, still
        waits for them."""
        entered = threading.Event()
        seen: list[object] = []

        def owner() -> None:
            scope = Scope(this_task())
            child = this_task().spawn(parked, entered, scope=scope)
            this_task().stop.wait(DUE)
            seen.extend([scope.cancel().join(DUE), child.wait(0)])

        task = rt.spawn(owner)
        assert entered.wait(DUE)
        assert task.cancel().join(DUE)
        assert seen == [True, True]  # joined, and the child had seen its stop

    def test_async_with_on_the_loop(self, rt: Runtime) -> None:
        """Leaving async with waits as ajoin(), the loop running meanwhile."""
        entered = threading.Event()

        async def owner() -> bool:
            async with Scope(this_task()) as scope:
                child = this_task().spawn(parked, entered, scope=scope)
                await rt_wait(entered)
            return child.alive()

        assert rt.spawn(owner).wait(DUE) is False

    def test_leaving_async_with_cancelled_once_still_waits_then_raises(
        self, rt: Runtime
    ) -> None:
        """The owner's stop, a cancel, does not cut the exit short: its tasks
        are waited for, then the cancel is raised."""
        stopped, release = threading.Event(), threading.Event()

        async def owner() -> list[bool]:
            scope = Scope(rt)
            task = rt.spawn(held_once_stopped, stopped, release, scope=scope)
            leaving = asyncio.ensure_future(leave(scope))
            await rt_wait(stopped)  # the exit has cancelled it, and waits
            leaving.cancel()
            for _ in range(3):  # Ample for the cancel to end it, were it cut short
                await asyncio.sleep(0)
            pending = not leaving.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await leaving
            return [pending, task.alive()]

        try:
            assert rt.spawn(owner).wait(DUE) == [True, False]
        finally:
            release.set()

    def test_leaving_async_with_cancelled_again_and_again_still_waits(
        self, rt: Runtime
    ) -> None:
        """However often the owner is told to stop, its exit waits for its
        tasks: none is killed, and the cancel is raised once they have ended."""
        stopped, release = threading.Event(), threading.Event()

        async def owner() -> list[bool]:
            scope = Scope(rt)
            task = rt.spawn(held_once_stopped, stopped, release, scope=scope)
            leaving = asyncio.ensure_future(leave(scope))
            await rt_wait(stopped)  # the exit has cancelled it, and waits
            for _ in range(3):
                leaving.cancel()
                await asyncio.sleep(0)
            pending = not leaving.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await leaving
            return [pending, task.lost, task.alive()]

        try:
            assert rt.spawn(owner).wait(DUE) == [True, False, False]
        finally:
            release.set()

    def test_a_stop_then_a_kill_during_the_exit_kills_what_is_left(
        self, rt: Runtime
    ) -> None:
        """The owner's stop left the block and the exit waits; its kill ends
        the wait and kills the task still running."""
        stopped, release = threading.Event(), threading.Event()
        child, owner = in_async_with(rt, held_once_stopped, stopped, release)
        try:
            owner.cancel()
            assert stopped.wait(DUE)  # only the exit stops it: it has begun
            owner.kill()
            assert owner.join(DUE)
            assert child.lost
        finally:
            release.set()

    def test_a_kill_in_the_block_kills_with_no_wait(self, rt: Runtime) -> None:
        """Killed before the exit began: it kills at once."""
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
        child = rt.spawn(held_once_stopped, stopped, release, scope=scope)

        async def owner() -> None:
            async with scope:
                asyncio.current_task().cancel()  # type: ignore[union-attr]
                await asyncio.sleep(0)  # raises it, as an expired timeout does

        async def noop() -> None:
            pass

        try:
            task = rt.spawn(owner)
            assert stopped.wait(DUE)  # the exit has begun
            task.cancel()
            # The loop runs callbacks in order: the owner has taken its stop
            # once a task spawned after it has run
            rt.spawn(noop).wait(DUE)
            assert task.alive() and not child.lost  # still waiting
        finally:
            release.set()
        assert task.join(DUE)
        assert not child.lost

    def test_leaving_async_with_killed_with_no_cancel_before_kills_what_is_left(
        self, rt: Runtime
    ) -> None:
        """A kill is a kill as the first cancel the owner gets, too."""
        stopped, release = threading.Event(), threading.Event()
        scope = Scope(rt)
        child = rt.spawn(held_once_stopped, stopped, release, scope=scope)

        try:
            task = rt.spawn(leave, scope)
            assert stopped.wait(DUE)  # the exit has begun
            task.kill()
            assert task.join(DUE)
            assert child.lost
        finally:
            release.set()

    def test_ajoin_from_one_of_its_tasks_is_refused(self, rt: Runtime) -> None:
        """A task cannot wait for itself: refused as join() refuses it; the
        cancel before it has reached every task, its own too."""
        scope = Scope(rt)
        (other,) = started(rt, scope, 1)

        async def joins_its_own_scope() -> bool:
            return await scope.cancel().ajoin()

        member = rt.spawn(joins_its_own_scope, scope=scope)
        with pytest.raises(RuntimeError, match="cannot wait for itself"):
            member.wait(DUE)
        assert other.wait(DUE) is True  # it saw its stop

    def test_a_scheduler_job_is_stopped_and_waited_for(self, rt: Runtime) -> None:
        """Its job alone: the scheduler, in no scope, runs on."""
        sched, scope = Scheduler(rt), Scope(rt)
        entered: Chan[bool] = Chan(None)
        job = sched.spawn(parked_on, entered, scope=scope)
        assert entered.recv(DUE)
        assert scope.cancel().join(DUE)
        assert not job.alive()
        assert sched.spawn(int, "7").wait(DUE) == 7


async def rt_wait(event: threading.Event) -> None:
    """Await *event* from the loop, on a thread."""
    assert await asyncio.to_thread(event.wait, DUE)


async def leave(scope: Scope) -> None:
    """Enter *scope*'s ``async with`` and leave it at once."""
    async with scope:
        pass


def in_async_with(rt: Runtime, fn: Any, *args: Any) -> tuple[Task, Task]:
    """A scope with one task running *fn*, and its owner waiting inside
    ``async with``; returns the task and the owner. The task is spawned from
    here, in a scope of the runtime's: only leaving the block stops it."""
    scope = Scope(rt)
    child = rt.spawn(fn, *args, scope=scope)
    inside = threading.Event()

    async def owner() -> None:
        async with scope:
            inside.set()
            await asyncio.Event().wait()  # until cancelled

    task = rt.spawn(owner)
    assert inside.wait(DUE)
    return child, task


def told(entered: threading.Event, stops: list[StopSignal]) -> bool:
    """parked(), leaving the task's stop in *stops* first."""
    stops.append(this_task().stop)
    return parked(entered)


def spawned_by_a_task_that_ended(rt: Runtime, scope: Scope) -> tuple[Task, StopSignal]:
    """A task spawned into *scope* by a task that has returned since, and the
    stop it runs with."""
    entered, stops = threading.Event(), list[StopSignal]()

    def helper() -> Task:
        task = rt.spawn(told, entered, stops, scope=scope)
        assert entered.wait(DUE)
        return task

    return rt.spawn(helper).wait(DUE), stops[0]


def an_owner(rt: Runtime, scope: Scope | None = None) -> tuple[Task, TaskContext]:
    """A task in *scope* that runs until stopped, and its context."""
    contexts: Chan[TaskContext] = Chan(1)

    def owner() -> None:
        contexts.send(this_task())
        this_task().stop.wait(DUE)

    return rt.spawn(owner, scope=scope), contexts.recv(DUE)


def cancels_seen(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The ids of the tasks cancelled from now on, in order: as the runtime
    cancels each, which a cancel through the tree reaches too."""
    seen: list[int] = []
    cancel = _Runtime._cancel

    def recorded(rt: _Runtime, t: _Task) -> None:
        seen.append(t.id)
        cancel(rt, t)

    monkeypatch.setattr(_Runtime, "_cancel", recorded)  # Private
    return seen


class TestOwner:
    """A stop of a scope's owner stops its tasks, whoever spawns them."""

    def test_a_scope_of_a_task_stops_with_it(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        tasks = started(rt, Scope(context), 2)
        owning.cancel()
        assert [task.wait(DUE) for task in tasks] == [True, True]

    @pytest.mark.parametrize(
        "make",
        [
            lambda rt: Pool(rt, 1),
            lambda rt: Pool(this_task(), 1),
            lambda rt: After(rt, Promise()),
            lambda rt: Group(rt),
            lambda rt: Scheduler(rt),
            lambda rt: None,
        ],
        ids=["Pool", "Pool of a task", "After", "Group", "Scheduler", "None"],
    )
    def test_nothing_else_owns_a_scope(self, rt: Runtime, make: Any) -> None:
        """What only says where or when a task runs is stopped by nobody."""

        def owner() -> None:
            with pytest.raises(TypeError, match="a Scope belongs to a Runtime"):
                Scope(make(rt))

        rt.spawn(owner).wait(DUE)

    def test_a_spawn_takes_no_other_thing_for_a_scope(self, rt: Runtime) -> None:
        with pytest.raises(TypeError, match="scope must be a Scope"):
            rt.spawn(fails, scope=rt)  # type: ignore[arg-type]

    def test_a_task_of_a_given_owner_is_not_its_spawning_tasks(
        self, rt: Runtime
    ) -> None:
        owning, context = an_owner(rt)
        task, its_stop = spawned_by_a_task_that_ended(rt, Scope(context))
        assert not its_stop.is_set()  # the task that spawned it has ended
        owning.cancel()
        assert task.wait(DUE) is True

    def test_a_spawn_once_the_owner_stopped_is_refused(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        scope = Scope(context)
        owning.cancel()
        entered = threading.Event()
        with pytest.raises(StoppedError, match="owner"):
            rt.spawn(parked, entered, scope=scope)
        assert not entered.is_set()

    @pytest.mark.parametrize("pooled", [False, True], ids=["runtime", "pool"])
    def test_a_spawn_the_owners_cancel_overtakes_is_cancelled(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch, pooled: bool
    ) -> None:
        """The cancel comes past the scope's check, before the task is made:
        the task is cancelled as it is held."""
        owning, context = an_owner(rt)
        spawn_for = rt._spawn_for  # Private: called past the scope's check

        def cancels_first(*args: Any, **kwargs: Any) -> Task:
            owning.cancel()
            return spawn_for(*args, **kwargs)

        monkeypatch.setattr(rt, "_spawn_for", cancels_first)
        on: Spawner = Pool(rt, 1) if pooled else rt
        late = on.spawn(parked, threading.Event(), scope=Scope(context))
        assert late.wait(DUE) is True

    def test_an_owner_made_by_hand_is_refused(self, rt: Runtime) -> None:
        """It belongs to no runtime: no cancel of it could reach the scope."""
        fake = TaskContext(1, "fake", rt.lg, StopSignal())
        with pytest.raises(RuntimeError, match="made by hand"):
            Scope(fake)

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

    def test_one_left_open_is_freed_once_its_tasks_have_ended(
        self, rt: Runtime, busy: TaskContext
    ) -> None:
        scope = Scope(busy)
        freed = weakref.ref(scope)
        assert rt.spawn(lambda: None, scope=scope).join(DUE)
        del scope

        def collected() -> bool:
            gc.collect()
            return freed() is None

        assert wait_until(collected, DUE)

    def test_of_this_task_a_task_is_the_owners_whoever_spawns_it(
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

    def test_an_owner_that_ends_leaves_its_tasks_running(self, rt: Runtime) -> None:
        """Its end stops none; a cancel of it, ended, still reaches them."""
        entered = threading.Event()

        def owner() -> Task:
            task = rt.spawn(parked, entered, scope=Scope(this_task()))
            assert entered.wait(DUE)
            return task  # the scope is left open

        owning = rt.spawn(owner)
        task = owning.wait(DUE)
        assert owning.join(0) and task.alive()
        owning.cancel()
        assert task.wait(DUE) is True

    def test_a_task_of_an_ended_owners_scope_spawns_into_it(self, rt: Runtime) -> None:
        """The scope stays open while it holds a task: what that task spawns
        through this_task() joins it, and the owner's cancel reaches both."""
        entered, spawned = threading.Event(), threading.Event()
        peers: Chan[Task] = Chan(1)

        def first() -> bool:
            assert spawned.wait(DUE)
            peers.send(this_task().spawn(parked, entered))
            return this_task().stop.wait(DUE)

        def owner() -> Task:
            return rt.spawn(first, scope=Scope(this_task()))

        owning = rt.spawn(owner)
        task = owning.wait(DUE)
        spawned.set()  # once the owner has ended
        peer = peers.recv(DUE)
        assert entered.wait(DUE)
        owning.cancel()
        assert [task.wait(DUE), peer.wait(DUE)] == [True, True]

    @pytest.mark.parametrize("on", ["runtime", "pool", "pool of another task"])
    def test_a_task_is_its_scopes_owners_whatever_spawns_it(
        self, rt: Runtime, on: str
    ) -> None:
        """Another task's this_task() under the pool changes nothing."""
        owning, context = an_owner(rt)
        other, others = an_owner(rt)
        spawners: dict[str, Spawner] = {"runtime": rt, "pool": Pool(rt, 1)}
        spawner = spawners.get(on, Pool(others, 1))
        (task,) = started(spawner, Scope(context), 1)
        assert other.cancel().join(DUE) and task.alive()
        owning.cancel()
        assert task.wait(DUE) is True

    def test_this_task_spawns_into_another_scope_than_its_own(
        self, rt: Runtime
    ) -> None:
        """scope= is where the task goes; left out, the caller's scope."""
        entered = threading.Event()
        own, given = Scope(rt), Scope(rt)

        def spawns() -> Task:
            return this_task().spawn(parked, entered, scope=given)

        task = rt.spawn(spawns, scope=own).wait(DUE)
        assert entered.wait(DUE)
        assert own.cancel().join(DUE)
        assert given.tasks == (task,)
        assert given.cancel().join(DUE)

    def test_a_kill_of_the_owner_kills_its_tasks(self, rt: Runtime) -> None:
        """A thread, which nothing ends, is lost at once: the owner and its
        task both."""
        entered, release = threading.Event(), threading.Event()
        tasks: Chan[Task] = Chan(1)

        def deaf_owner() -> None:
            scope = Scope(this_task())
            tasks.send(rt.spawn(stubborn, entered, release, scope=scope))
            release.wait(DUE)

        owning = rt.spawn(deaf_owner)
        try:
            task = tasks.recv(DUE)
            assert entered.wait(DUE)
            assert owning.kill().lost
            assert task.lost
        finally:
            release.set()

    def test_a_scheduler_job_stops_with_the_given_owner(self, rt: Runtime) -> None:
        owning, context = an_owner(rt)
        entered: Chan[bool] = Chan(None)
        job = Scheduler(rt).spawn(parked_on, entered, scope=Scope(context))
        assert entered.recv(DUE)
        owning.cancel()
        assert job.wait(DUE) is True  # it saw its stop


class TestSpawn:
    """scope.spawn() is its owner's spawn() with the scope as scope=."""

    @pytest.mark.parametrize("of", ["runtime", "task", "scope", "scope of a task"])
    def test_a_task_is_in_the_scope_whatever_owns_it(
        self, rt: Runtime, of: str
    ) -> None:
        owning, context = an_owner(rt)
        outer = Scope(context if of == "scope of a task" else rt)
        owners: dict[str, Any] = {"runtime": rt, "task": context}
        scope = Scope(owners.get(of, outer), task_type=Job)
        entered = threading.Event()
        job = scope.spawn(parked, entered)
        assert entered.wait(DUE)
        assert type(job) is Job and scope.tasks == (job,)
        assert outer.tasks == ((job,) if of.startswith("scope") else ())
        (owning if "task" in of else scope).cancel()
        assert job.wait(DUE) is True

    def test_its_options_are_the_spawns(self, spawning_rt: Runtime) -> None:
        done: Chan[TaskDone] = Chan(1)
        with Scope(spawning_rt, name="scope's") as scope:
            task = scope.spawn(
                in_task, name="own", done=done, target=Target.SCHED, derive_lg="sub"
            )
            name, lg_name, pid = task.wait(DUE)
            assert (task.name, name, done.recv(DUE).name) == ("own", "own", "own")
            assert lg_name.endswith("sub") and pid != os.getpid()
            assert scope.spawn(in_task).name == "scope's"

    def test_in_a_process_task(self, rt: Runtime) -> None:
        task = rt.spawn(spawned_by_a_scope_in_a_child, target=Target.ISOLATED)
        assert task.wait(DUE) == (True, True)

    def test_once_cancelled_it_is_refused(self, rt: Runtime) -> None:
        scope = Scope(rt).cancel()
        with pytest.raises(StoppedError, match="the scope was cancelled"):
            scope.spawn(fails)

    @pytest.mark.parametrize(
        "make",
        [
            lambda scope: Pool(scope, 1),
            lambda scope: After(scope, Promise()),
            lambda scope: Group(scope),
            lambda scope: Group(scope, 1),
        ],
        ids=["Pool", "After", "Group", "Group with a limit"],
    )
    def test_nothing_goes_in_front_of_a_scope(self, rt: Runtime, make: Any) -> None:
        with pytest.raises(TypeError, match="as scope= of the spawn"):
            make(Scope(rt))


def in_task() -> tuple[str, str, int]:
    """The task's name, its logger's and its process."""
    return this_task().name, this_task().lg.name, os.getpid()


def spawned_by_a_scope_in_a_child() -> tuple[bool, bool]:
    """In a process task: whether a scope there holds what it spawns, in the
    child and in a process of its own, and ends it."""
    entered: Chan[bool] = Chan(None)
    with Scope(this_task()) as scope:
        here = scope.spawn(parked_on, entered, target=Target.LOCAL)
        apart = scope.spawn(parked_on, entered, target=Target.ISOLATED)
        assert entered.recv(DUE) and entered.recv(DUE)
        kept = scope.tasks == (here, apart)
    return kept, not (here.alive() or apart.alive())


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
        top = this_task().spawn(chain, spawned, 1, scope=scope)
        tasks = (top, spawned.recv(DUE))
        kept = scope.tasks == tasks
    return kept and not any(task.alive() for task in tasks)


async def achained_in_a_child() -> bool:
    return await asyncio.to_thread(chained_in_a_child)


class TestMembers:
    """What a scope's task spawns through this_task() is in the scope too."""

    def test_at_any_depth(self, rt: Runtime) -> None:
        scope, spawned = Scope(rt, name="member"), Chan[Task](None)
        top = rt.spawn(chain, spawned, 2, scope=scope)
        tasks = {top, spawned.recv(DUE), spawned.recv(DUE)}  # sent in any order
        assert set(scope.tasks) == tasks
        assert [task.name for task in tasks] == ["member"] * 3
        assert scope.cancel().join(DUE)
        assert not any(task.alive() for task in tasks)

    def test_a_tasks_cancel_leaves_what_it_spawned(self, rt: Runtime) -> None:
        scope, spawned = Scope(rt), Chan[Task](None)
        top = rt.spawn(chain, spawned, 1, scope=scope)
        below = spawned.recv(DUE)
        assert top.cancel().wait(DUE) is True
        assert scope.tasks == (below,)
        assert scope.cancel().join(DUE)

    @pytest.mark.parametrize("on", [lambda rt: rt, lambda rt: Pool(rt, 1)])
    def test_one_spawned_on_the_runtime_is_not(self, rt: Runtime, on: Any) -> None:
        scope, entered = Scope(rt), threading.Event()
        task = rt.spawn(lambda: on(rt).spawn(parked, entered), scope=scope).wait(DUE)
        assert entered.wait(DUE)
        assert scope.cancel().join(DUE)
        assert task.alive()
        assert task.cancel().wait(DUE) is True

    def test_once_the_scope_is_cancelled_a_spawn_is_refused(self, rt: Runtime) -> None:
        """Refused with StoppedError: the task, cancelled, ends as stopped."""
        scope, entered, go = Scope(rt), threading.Event(), threading.Event()
        refused: list[str] = []

        def spawns_late() -> None:
            stubborn(entered, go)
            try:
                this_task().spawn(fails)
            except StoppedError as e:
                refused.append(str(e))
                raise

        task = rt.spawn(spawns_late, scope=scope)
        assert entered.wait(DUE)
        assert not scope.cancel().join(0)
        go.set()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert refused == ["the scope was cancelled: it takes no more tasks"]

    @pytest.mark.parametrize("call", [chained_in_a_child, achained_in_a_child])
    def test_in_a_process_task(self, rt: Runtime, call: Any) -> None:
        assert rt.spawn(call, target=Target.ISOLATED).wait(DUE) is True


class TestNested:
    """A scope of another, or of a task in another."""

    @pytest.mark.parametrize("on_this_task", [False, True])
    def test_it_ends_with_the_outer(self, rt: Runtime, on_this_task: bool) -> None:
        outer, spawned = Scope(rt), Chan[Task](None)
        _, context = an_owner(rt, outer)
        inner = Scope(context if on_this_task else outer)
        tasks = (rt.spawn(chain, spawned, 1, scope=inner), spawned.recv(DUE))
        assert inner.tasks == tasks
        assert set(tasks) < set(outer.tasks)
        assert outer.cancel().join(DUE)
        assert not any(task.alive() for task in tasks)
        with pytest.raises((RuntimeError, StoppedError)):
            rt.spawn(fails, scope=inner)

    def test_its_cancel_leaves_the_outers_tasks(self, rt: Runtime) -> None:
        outer = Scope(rt)
        inner = Scope(outer)
        (mine,) = started(rt, outer, 1)
        started(rt, inner, 1)
        assert inner.cancel().join(DUE)
        assert outer.tasks == (mine,)
        assert outer.cancel().join(DUE)


class TestPool:
    """A scope's tasks spawned through a Pool: at most so many run, the rest
    pending; cancel() stops them all."""

    def test_cancel_ends_a_pending_task_too(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pending task is cancelled first: the running one, ending,
        frees no slot for it to launch on."""
        scope, pool = Scope(rt), Pool(rt, 1)
        entered, called = threading.Event(), threading.Event()
        task = pool.spawn(parked, entered, scope=scope)
        assert entered.wait(DUE)
        late = pool.spawn(called.set, scope=scope)
        assert scope.tasks == (task, late)
        cancelled = cancels_seen(monkeypatch)
        # Cancelled, the pending task ends at once
        assert scope.cancel().join(DUE)
        assert cancelled == [late.id, task.id]
        assert task.wait(0) is True
        with pytest.raises(StoppedError):
            late.wait(0)
        assert not called.is_set()

    def test_an_owners_stop_ends_a_pending_task_first(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owning, context = an_owner(rt)
        scope, pool = Scope(context), Pool(rt, 1)
        entered, called = threading.Event(), threading.Event()
        task = pool.spawn(parked, entered, scope=scope)
        assert entered.wait(DUE)
        late = pool.spawn(called.set, scope=scope)
        cancelled = cancels_seen(monkeypatch)
        owning.cancel()
        assert task.wait(DUE) is True
        with pytest.raises(StoppedError):
            late.wait(DUE)
        assert [i for i in cancelled if i != owning.id] == [late.id, task.id]
        assert not called.is_set()

    def test_on_a_pool_on_a_scheduler_cancel_ends_a_pending_job(
        self, rt: Runtime
    ) -> None:
        """The pending job is the scope's as it is spawned, never reaches a
        worker, and ends as the scope's cancel reaches it."""
        scope, pool = Scope(rt), Pool(Scheduler(rt), 1)
        entered: Chan[bool] = Chan(None)
        job = pool.spawn(parked_on, entered, scope=scope)
        assert entered.recv(DUE)
        late = pool.spawn(fails, scope=scope)
        with pytest.raises(TimeoutError):
            late.wait_accepted(0)  # pending: no worker has it
        assert scope.tasks == (job, late)
        assert scope.cancel().join(DUE)
        assert job.wait(0) is True
        with pytest.raises(StoppedError):
            late.wait(0)

    def test_what_its_tasks_spawn_takes_no_slot(self, rt: Runtime) -> None:
        """The pool bounds what is handed to it, not what that spawns, which
        is in the scope all the same. Both holding a slot, each parent's child
        runs."""
        both = threading.Barrier(2)

        def parent() -> tuple[bool, bool]:
            both.wait(DUE)
            checked = threading.Event()
            child = this_task().spawn(checked.wait, DUE)
            held = child in scope.tasks  # running until checked
            checked.set()
            return held, child.wait(DUE)

        scope, pool = Scope(rt), Pool(rt, 2)
        parents = [pool.spawn(parent, scope=scope) for _ in range(2)]
        assert [p.wait(DUE) for p in parents] == [(True, True), (True, True)]
        assert scope.cancel().join(DUE)

    def test_one_of_its_tasks_spawning_on_the_pool_goes_through_it(
        self, rt: Runtime
    ) -> None:
        """From anywhere: its one slot held by the caller, the task is
        pending."""

        def parent() -> bool:
            child = pool.spawn(int, 1, scope=scope)
            try:
                child.wait_accepted(0)
            except TimeoutError:
                return True
            return False

        scope, pool = Scope(rt), Pool(rt, 1)
        assert pool.spawn(parent, scope=scope).wait(DUE) is True
        assert scope.cancel().join(DUE)

    @pytest.mark.parametrize(
        "nest",
        [
            lambda: (this_task(), Scope(this_task())),
            lambda: (Pool(this_task(), 1), Scope(this_task())),
            lambda: (this_task(), Scope(Scope(this_task()))),
        ],
        ids=["scope", "another pool", "scope of a scope"],
    )
    def test_a_scope_of_one_of_its_tasks_takes_no_slot(
        self, rt: Runtime, nest: Callable[[], tuple[Spawner, Scope]]
    ) -> None:
        """The one slot held by the parent, what it spawns through
        this_task() in a scope of its own runs, and is in the outer scope
        too."""

        def parent() -> tuple[bool, bool]:
            on, own = nest()
            with own as inner:
                checked = threading.Event()
                child = on.spawn(checked.wait, DUE, scope=inner)
                held = child in scope.tasks  # running until checked
                checked.set()
                return held, child.wait(DUE)

        scope, pool = Scope(rt), Pool(rt, 1)
        assert pool.spawn(parent, scope=scope).wait(DUE) == (True, True)
        assert scope.cancel().join(DUE)

    def test_what_its_tasks_spawn_takes_no_slot_of_any_pool(self, rt: Runtime) -> None:
        """Through a pool in front of another, into a nested scope: the parent
        holds a slot of each, the child takes neither, and is in both scopes."""

        def parent() -> tuple[bool, bool]:
            checked = threading.Event()
            child = this_task().spawn(checked.wait, DUE)
            held = child in outer.tasks and child in inner.tasks
            checked.set()
            return held, child.wait(DUE)

        outer = Scope(rt)
        inner = Scope(outer)
        pool = Pool(Pool(rt, 1), 1)
        assert pool.spawn(parent, scope=inner).wait(DUE) == (True, True)
        assert outer.cancel().join(DUE)

    def test_one_pool_bounds_several_scopes_each_owning_its_tasks(
        self, rt: Runtime
    ) -> None:
        pool = Pool(rt, 1)
        one, other = Scope(rt), Scope(rt)
        entered, later = threading.Event(), threading.Event()
        first = pool.spawn(parked, entered, scope=one)
        assert entered.wait(DUE)
        second = pool.spawn(parked, later, scope=other)
        assert one.tasks == (first,) and other.tasks == (second,)
        assert not later.is_set()  # pending: the one slot is the first's
        assert one.cancel().join(DUE)  # its task ends: the slot launches the second
        assert later.wait(DUE)
        assert other.cancel().join(DUE)

    def test_its_cancel_ends_a_pending_task_while_another_scope_holds_the_slot(
        self, rt: Runtime
    ) -> None:
        """The cancel reaches the pending task, which ends at once: it does not
        wait for the other scope's task to give the slot back."""
        pool = Pool(rt, 1)
        one, other = Scope(rt), Scope(rt)
        entered = threading.Event()
        holder = pool.spawn(parked, entered, scope=other)
        assert entered.wait(DUE)
        called = threading.Event()
        late = pool.spawn(called.set, scope=one)
        assert one.cancel().join(0)
        assert holder.alive()
        with pytest.raises(StoppedError):
            late.wait(0)
        assert other.cancel().join(DUE)
        assert not called.is_set()


class TestTasks:
    def test_a_failure_stays_with_its_task(self, rt: Runtime) -> None:
        """The others run on; the failed one raises its error to a wait."""
        scope = Scope(rt)
        (other,) = started(rt, scope, 1)
        failed = rt.spawn(fails, scope=scope)
        assert failed.join(DUE)
        assert other.alive()
        with pytest.raises(ValueError, match="boom"):
            failed.wait(0)
        assert scope.cancel().join(DUE)

    def test_an_ended_task_is_dropped(self, rt: Runtime) -> None:
        """tasks lists those still running only."""
        scope = Scope(rt)
        (running,) = started(rt, scope, 1)
        ended = rt.spawn(fails, scope=scope)
        assert ended.join(DUE)
        assert scope.tasks == (running,)
        assert scope.cancel().join(DUE)

    def test_a_task_is_found_by_its_id(self, rt: Runtime) -> None:
        """Its own, and a nested scope's; None for an id it does not hold."""
        scope = Scope(rt)
        (own,) = started(rt, scope, 1)
        (nested,) = started(rt, Scope(scope), 1)
        assert scope.task(own.id) is own
        assert scope.task(nested.id) is nested
        assert scope.task(-1) is None
        assert scope.cancel().join(DUE)

    def test_an_ended_task_is_found_no_more(self, rt: Runtime) -> None:
        """As tasks lists it no more."""
        scope = Scope(rt)
        ended = rt.spawn(fails, scope=scope)
        assert ended.join(DUE)
        assert scope.task(ended.id) is None
        assert scope.cancel().join(DUE)

    def test_done_is_told_its_end(self, rt: Runtime) -> None:
        """The task's end goes to *done*; join() waits for it all the same."""
        scope = Scope(rt)
        done: Chan[TaskDone] = Chan(None)
        entered = threading.Event()
        task = rt.spawn(parked, entered, name="parked", done=done, scope=scope)
        assert entered.wait(DUE)
        assert scope.cancel().join(DUE)
        end = done.recv(DUE)
        assert (end.task_id, end.name, end.result) == (task.id, "parked", True)

    def test_a_task_is_dropped_only_once_marked_ended(self, rt: Runtime) -> None:
        """Its end hooks run before it is marked ended: a join in between
        still finds and waits for it, so none is left alive after join()."""
        scope = Scope(rt)
        (task,) = started(rt, scope, 1)
        in_scope: list[bool] = []
        task._when_ended(lambda: in_scope.append(task in scope.tasks))  # Private
        assert scope.cancel().join(DUE)
        assert in_scope == [True]
        assert scope.tasks == ()

    def test_a_task_marked_ended_is_no_longer_listed(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Between its mark and the scope's own wake, an ended task is not
        among the tasks still running."""
        scope, listed = Scope(rt), list[bool]()
        spawn_for = rt._spawn_for  # Private: returns before the scope holds it

        def watched(*args: Any, **kwargs: Any) -> Task:
            task = spawn_for(*args, **kwargs)
            task._once_ended(lambda: listed.append(task in scope.tasks))
            return task

        monkeypatch.setattr(rt, "_spawn_for", watched)
        started(rt, scope, 1)
        assert scope.cancel().join(DUE)
        assert listed == [False]

    def test_no_task_outlives_a_cancel_that_races_its_spawn(self, rt: Runtime) -> None:
        """Each spawn either is refused or its task is waited for by join()."""
        for _ in range(ROUNDS):
            scope = Scope(rt)
            spawned: list[Task] = []

            def spawn_until_refused() -> None:
                while True:
                    try:
                        entered = threading.Event()
                        spawned.append(rt.spawn(parked, entered, scope=scope))
                    except StoppedError:
                        return

            spawner = threading.Thread(target=spawn_until_refused)
            spawner.start()
            assert scope.cancel().join(DUE)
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


def settled() -> Promise[None]:
    """A promise settled already."""
    promise: Promise[None] = Promise()
    promise.settle(None)
    return promise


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


def local_scope_classes() -> tuple[str, str]:
    """In a task of a scope: the class of a task in an untyped scope made
    here, spawned by this_task(), and through a pool on it."""
    me, local = this_task(), Target.LOCAL
    with Scope(me) as scope:
        direct = me.spawn(identity, 1, target=local, scope=scope)
        pooled = Pool(me, 2).spawn(identity, 1, target=local, scope=scope)
        return type(direct).__name__, type(pooled).__name__


def holds_one_in_a_local_scope(pooled: bool, ids: Chan[tuple[int, str | None]]) -> bool:
    """In a task of a scope: spawn one LOCAL in an untyped scope made here,
    by this_task() or through a pool on it; send its id and name, then wait
    for the stop."""
    me = this_task()
    on: Spawner = Pool(me, 2) if pooled else me
    task = on.spawn(stays, target=Target.LOCAL, scope=Scope(me))
    ids.send((task.id, task.name))
    return this_task().stop.wait(DUE)


def names_a_spawn() -> str | None:
    """The name of a task spawned here without one."""
    return this_task().spawn(int, target=Target.LOCAL).name


def named_past_a_sibling(target: Target, done: Chan[TaskDone]) -> list[str | None]:
    """In a task of a scope: the names of tasks in two unnamed scopes of this
    task, one made here and one in a task of a named scope beside them, each
    spawned into by that task and by this one, and of what each spawns."""
    me = this_task()
    x, scopes = Scope(me, name="x"), [Scope(me)]

    def spawned() -> list[str | None]:
        call = functools.partial(me.spawn, names_a_spawn, target=target, done=done)
        tasks = [call(scope=scope) for scope in scopes]
        return [name for task in tasks for name in (task.name, task.wait(DUE))]

    def in_x() -> list[str | None]:
        scopes.append(Scope(me))
        return spawned()

    names: list[str | None] = x.spawn(in_x, target=Target.LOCAL).wait(DUE)
    return names + spawned()


def made_in_a_grandchild(target: Target) -> str:
    """In a task of a scope: run one in another process, in an untyped scope
    made here; the class of what that one spawns there."""
    me = this_task()
    with Scope(me) as scope:
        task = me.spawn(made_through_its_task, target=target, scope=scope)
        return str(task.wait(DUE))


def made_through_its_task() -> str:
    return type(this_task().spawn(identity, 1, target=Target.LOCAL)).__name__


def refuses_a_local_class() -> str:
    """In a task of a scope: the error a spawn in a scope made here of a class
    that does not pickle raises."""
    scope = Scope(this_task(), task_type=needs_a_local_class())
    try:
        this_task().spawn(identity, 1, target=Target.LOCAL, scope=scope)
    except TypeError as e:
        return str(e)
    return "spawned"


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
        with Scope(rt, task_type=Job) as scope:
            (job,) = started(rt, scope, 1)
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
        with Scope(rt, task_type=Job) as scope:
            rt.spawn(chain, spawned, 1, scope=scope)
            child = spawned.recv(DUE)
            assert type(child) is Job
            assert child.label == ""

    def test_a_childs_handle_is_of_the_class_the_scope_holds(self, rt: Runtime) -> None:
        """A process task's child asks the main runtime: the scope there holds
        the task as its class, and the child's own handle is of it too."""
        with Scope(rt, task_type=Job) as scope:
            isolated = Target.ISOLATED
            asker = rt.spawn(asks_the_main_runtime, target=isolated, scope=scope)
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
        with Scope(rt, task_type=Job) as scope:
            asker = sched.spawn(joins_the_main_scope, names, scope=scope)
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
        with Scope(spawning_rt, task_type=Job) as scope:
            call = (spawns_each_target, seen)
            asker = spawning_rt.spawn(*call, target=target, scope=scope)
            got = [seen.recv(DUE) for _ in range(3)]
            assert asker.join(DUE)
        assert got == [("Job", "")] * 3

    @pytest.mark.parametrize("call", [joins_the_main_scope, ajoins_the_main_scope])
    def test_a_task_a_process_task_spawns_locally_is_held_as_the_class(
        self, rt: Runtime, call: Any
    ) -> None:
        """Run in the process task's child, and joined to the scope here."""
        names = Chan[str](None)
        with Scope(rt, task_type=Job) as scope:
            asker = rt.spawn(call, names, target=Target.ISOLATED, scope=scope)
            assert names.recv(DUE) == "Job"
            assert wait_until(lambda: len(scope.tasks) == 2, DUE)
            (joined,) = [task for task in scope.tasks if task != asker]
            assert type(joined) is Job

    def test_a_schedulers_own_tasks_are_not_in_its_scope(self, rt: Runtime) -> None:
        """Its process and its workers spawn tasks of their own, LOCAL: of the
        scheduler, the scope holds its task alone."""
        policy = SchedulerPolicy(min_workers=1, max_workers=1)
        with Scope(rt, task_type=Job) as scope:
            sched = Scheduler(rt, policy, scope=scope, kind=TaskKind.PROCESS)
            assert sched.spawn(identity, 7).wait(DUE) == 7
            assert scope.tasks == (sched,)

    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_local_class_is_refused_for_a_task_in_another_process(
        self, spawning_rt: Runtime, target: Target
    ) -> None:
        local = needs_a_local_class()
        with Scope(spawning_rt, task_type=local) as scope:
            with pytest.raises(TypeError, match="define it at module level"):
                spawning_rt.spawn(identity, 1, target=target, scope=scope)
            assert not scope.tasks

    def test_a_class_a_worker_cannot_import_fails_only_the_spawn_there(
        self, rt: Runtime, ghost: type[Task]
    ) -> None:
        """The worker, and a job of it in no scope, run on."""
        go, seen = Chan[bool](None), Chan[str](None)
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        bystander = sched.spawn(waits_for, go)
        with Scope(rt, task_type=ghost) as scope:
            assert sched.spawn(tries_a_spawn, seen, scope=scope).wait(DUE) == 7
            error = seen.recv(DUE)
            assert "Ghost cannot be imported" in error and "__main__" in error
        go.send(True)
        assert bystander.wait(DUE) == 42

    def test_a_class_a_process_task_cannot_import_fails_only_the_spawn_there(
        self, rt: Runtime, ghost: type[Task]
    ) -> None:
        seen = Chan[str](None)
        with Scope(rt, task_type=ghost) as scope:
            task = rt.spawn(tries_a_spawn, seen, target=Target.ISOLATED, scope=scope)
            assert task.wait(DUE) == 7
            error = seen.recv(DUE)
            assert "Ghost cannot be imported" in error and "__main__" in error

    @pytest.mark.parametrize("where", ["here", "worker", "process task"])
    def test_a_scope_made_in_a_task_gives_its_own_class(
        self, spawning_rt: Runtime, where: str
    ) -> None:
        """Not the outer scope's, through a pool or not: in every process, as
        in this one."""
        targets = {"here": Target.LOCAL, "worker": Target.SCHED}
        target = targets.get(where, Target.ISOLATED)
        with Scope(spawning_rt, task_type=Job) as scope:
            task = spawning_rt.spawn(local_scope_classes, target=target, scope=scope)
            assert task.wait(DUE) == ("Task", "Task")

    @pytest.mark.parametrize("pooled", [False, True], ids=["direct", "on a pool"])
    @pytest.mark.parametrize("where", ["worker", "process task"])
    def test_a_scope_made_in_a_child_is_held_here_as_it_makes(
        self, spawning_rt: Runtime, where: str, pooled: bool
    ) -> None:
        """The scope here holds a task of the child's scope as an object of the
        class that scope makes, named as it names it: as a scope made here
        would."""
        ids = Chan[tuple[int, str | None]](None)
        target = Target.SCHED if where == "worker" else Target.ISOLATED
        with Scope(spawning_rt, name="outer", task_type=Job) as scope:
            call = (holds_one_in_a_local_scope, pooled, ids)
            spawning_rt.spawn(*call, target=target, scope=scope)
            task_id, name = ids.recv(DUE)
            assert wait_until(lambda: scope.task(task_id) is not None, DUE)
            held = scope.task(task_id)
            assert held is not None
            assert type(held) is Task
            assert name == held.name == "outer"

    @pytest.mark.parametrize("name", ["outer", None])
    @pytest.mark.parametrize("target", list(Target))
    def test_an_unnamed_scope_names_its_tasks_as_the_one_it_is_in(
        self, spawning_rt: Runtime, target: Target, name: str | None
    ) -> None:
        """Not as that of the task that makes it or spawns them, in any process."""
        with Scope(spawning_rt, name=name) as scope:
            for of in (Target.LOCAL, Target.ISOLATED):
                done: Chan[TaskDone] = Chan(None)
                task = scope.spawn(named_past_a_sibling, of, done, target=target)
                assert task.wait(DUE) == [name] * 8
                assert [done.recv(DUE).name for _ in range(4)] == [name] * 4

    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_scope_made_in_a_child_is_the_scope_of_its_other_processes(
        self, spawning_rt: Runtime, target: Target
    ) -> None:
        """A task of it run in another process spawns as in that scope."""
        with Scope(spawning_rt, task_type=Job) as scope:
            call = (made_in_a_grandchild, target)
            task = spawning_rt.spawn(*call, target=Target.ISOLATED, scope=scope)
            assert task.wait(DUE) == "Task"

    def test_a_scope_made_in_a_child_takes_no_class_that_cannot_be_sent(
        self, rt: Runtime
    ) -> None:
        """The main process holds its tasks too: their class goes there."""
        with Scope(rt, task_type=Job) as scope:
            isolated = Target.ISOLATED
            task = rt.spawn(refuses_a_local_class, target=isolated, scope=scope)
            assert "Local cannot be sent" in task.wait(DUE)

    def test_a_local_class_is_taken_for_a_task_here(self, rt: Runtime) -> None:
        local = needs_a_local_class()
        with Scope(rt, task_type=local) as scope:
            task = rt.spawn(identity, 1, target=Target.LOCAL, scope=scope)
            assert type(task) is local
            assert task.wait(DUE) == 1

    def test_a_local_class_is_refused_by_a_scheduler(self, rt: Runtime) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        scope = Scope(rt, task_type=needs_a_local_class())
        with scope, pytest.raises(TypeError, match="define it at module level"):
            sched.spawn(identity, 1, scope=scope)

    @pytest.mark.parametrize("task_type", [Task, Other])
    @pytest.mark.parametrize("pooled", [False, True], ids=["direct", "on a pool"])
    def test_an_outer_scope_holds_the_inner_ones_object(
        self, rt: Runtime, pooled: bool, task_type: type[Task]
    ) -> None:
        """Of the inner scope's class, whatever the outer one's."""
        on: Spawner = Pool(rt, 4) if pooled else rt
        with Scope(rt, task_type=Job) as outer:
            inner = Scope(outer, task_type=task_type)
            (task,) = started(on, inner, 1)
            (held,) = inner.tasks
            (outers,) = outer.tasks
            assert type(task) is task_type and held is task and outers is task

    @pytest.mark.parametrize(
        "on",
        [
            lambda rt: Pool(rt, 1),
            lambda rt: After(rt, settled()),
            lambda rt: Group(rt),
            lambda rt: Group(rt, 1),
            lambda rt: Scheduler(rt, SchedulerPolicy(max_workers=1)),
        ],
        ids=["Pool", "After", "Group", "Group with a limit", "Scheduler"],
    )
    def test_whatever_spawns_it_a_task_is_of_the_class(
        self, rt: Runtime, on: Any
    ) -> None:
        with Scope(rt, task_type=Job) as scope:
            job = on(rt).spawn(identity, 7, scope=scope)
            assert type(job) is Job
            assert job.wait(DUE) == 7


def test_a_task_stopped_by_a_scopes_cancel_returns_its_result(rt: Runtime) -> None:
    """A task that returns on its stop gives its result; one cancelled on the
    loop raises StoppedError."""
    scope = Scope(rt)
    (task,) = started(rt, scope, 1)
    scope.cancel().join(DUE)
    assert task.wait(0) is True

    async def forever() -> None:
        await asyncio.Event().wait()

    scope = Scope(rt)
    looped = rt.spawn(forever, scope=scope)
    scope.cancel().join(DUE)
    with pytest.raises(StoppedError):
        looped.wait(0)
