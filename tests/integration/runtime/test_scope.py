# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks that end with their owner. close() stops those still running
and waits for each; a failure stays with its task; ended tasks are dropped."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    Pool,
    Runtime,
    Scheduler,
    Scope,
    StoppedError,
    Task,
    TaskDone,
    this_task,
)
from tests.helpers.lg import quiet_lg

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# Rounds a race test runs, each trying the interleaving anew
ROUNDS = 200


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg())
    runtime.start()
    yield runtime
    runtime.shutdown()


def parked(entered: threading.Event) -> bool:
    """Signal *entered*, then wait for the task's stop; True if it came."""
    entered.set()
    return this_task().token.wait(DUE)


def parked_on(entered: Chan[bool]) -> None:
    """parked(), signalling on a Chan: for a task in another process."""
    entered.send(True)
    this_task().token.wait(DUE)


def stubborn(entered: threading.Event, release: threading.Event) -> None:
    """Signal *entered*, then wait for *release*, deaf to the task's stop."""
    entered.set()
    release.wait(DUE)


def stopped_then_held(entered: threading.Event, release: threading.Event) -> bool:
    """Signal *entered*, wait for the stop, then for *release*: still running
    once stopped. True if the stop came."""
    entered.set()
    stopped = this_task().token.wait(DUE)
    release.wait(DUE)
    return stopped


def held_once_stopped(stopped: threading.Event, release: threading.Event) -> None:
    """Wait for the stop, signal *stopped*, then wait for *release*."""
    this_task().token.wait(DUE)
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
            assert task.lost and task.alive()
            assert scope.tasks == ()
        finally:
            release.set()
        assert task.join(DUE)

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
            this_task().token.wait(DUE)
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

    def test_aclose_cancelled_twice_kills_what_is_left(self, rt: Runtime) -> None:
        """A second cancel, the owner's kill, reaches its tasks: a thread deaf
        to its stop is declared lost, and the close ends."""
        entered, release = threading.Event(), threading.Event()

        async def owner() -> Task:
            scope = Scope(rt)
            task = scope.spawn(stubborn, entered, release)
            await rt_wait(entered)
            closing = asyncio.ensure_future(scope.aclose())
            await asyncio.sleep(0)  # aclose() starts, and waits
            closing.cancel()
            await asyncio.sleep(0)
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert scope.tasks == ()
            return task

        try:
            task = rt.spawn(owner).wait(DUE)
            assert task.lost
        finally:
            release.set()

    def test_async_with_left_on_a_cancel_then_killed_kills_what_is_left(
        self, rt: Runtime
    ) -> None:
        """The cancel that leaves the block is the owner's stop: its kill,
        the next, kills the task deaf to its stop, and the owner ends."""
        stopped, release = threading.Event(), threading.Event()
        spawned = threading.Event()
        children: list[Task] = []

        async def owner() -> None:
            async with Scope(rt) as scope:
                children.append(scope.spawn(held_once_stopped, stopped, release))
                spawned.set()
                await asyncio.Event().wait()  # until cancelled

        try:
            task = rt.spawn(owner)
            assert spawned.wait(DUE)
            task.cancel()
            assert stopped.wait(DUE)  # the close has begun
            task.kill()
            assert task.join(DUE)
            assert children[0].lost
        finally:
            release.set()

    def test_async_with_left_on_a_kill_kills_what_is_left(self, rt: Runtime) -> None:
        """Killed in the block: the close kills at once, with no wait for a
        task deaf to its stop."""
        entered, release = threading.Event(), threading.Event()
        children: list[Task] = []

        async def owner() -> None:
            async with Scope(rt) as scope:
                children.append(scope.spawn(stubborn, entered, release))
                await asyncio.Event().wait()  # until killed

        try:
            task = rt.spawn(owner)
            assert entered.wait(DUE)
            task.kill()
            assert task.join(DUE)
            assert children[0].lost
        finally:
            release.set()

    def test_a_stop_after_an_asyncio_cancel_is_still_a_stop(self, rt: Runtime) -> None:
        """A cancel from asyncio itself, an outer timeout's say, still pending
        as the block is left, does not make the owner's stop a kill."""
        stopped, release = threading.Event(), threading.Event()
        children: list[Task] = []

        async def owner() -> None:
            async with Scope(rt) as scope:
                children.append(scope.spawn(held_once_stopped, stopped, release))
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
            assert not children[0].lost
        finally:
            release.set()
        assert task.join(DUE)

    def test_aclose_killed_with_no_cancel_before_kills_what_is_left(
        self, rt: Runtime
    ) -> None:
        """A kill is a kill as the first cancel too: it is not taken for the
        owner's stop."""
        stopped, release = threading.Event(), threading.Event()
        children: list[Task] = []

        async def owner() -> None:
            scope = Scope(rt)
            children.append(scope.spawn(held_once_stopped, stopped, release))
            await scope.aclose()

        try:
            task = rt.spawn(owner)
            assert stopped.wait(DUE)  # the close has begun
            task.kill()
            assert task.join(DUE)
            assert children[0].lost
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

    def test_aclose_from_a_task_whose_spawn_is_under_way_is_refused(
        self, rt: Runtime
    ) -> None:
        """The task runs aclose() before its own spawn has returned to the
        scope: it is refused all the same, not left joining itself."""
        spawner = ReturnsOnceClosing(rt)
        scope = spawner.scope = Scope(spawner)

        async def closes_its_own_scope() -> bool:
            return await scope.aclose()

        member = scope.spawn(closes_its_own_scope)
        with pytest.raises(RuntimeError, match="cannot wait for itself"):
            member.wait(DUE)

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


class HeldSpawner:
    """Spawns on *rt*, each spawn() first waiting for *release*: a spawn
    under way, as a slow one is."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released = False  # by release, not by its DUE

    def spawn(self, fn: Any, *args: Any, **kwargs: Any) -> Task:
        self.entered.set()
        self.released = self.release.wait(DUE)
        return self.rt.spawn(fn, *args, **kwargs)


class ReturnsOnceClosing:
    """Spawns on *rt*, then returns only once *scope* is closing: the task's
    spawn is under way when the task itself closes the scope."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.scope: Scope | None = None

    def spawn(self, fn: Any, *args: Any, **kwargs: Any) -> Task:
        task = self.rt.spawn(fn, *args, **kwargs)
        # Nothing signals the close from inside aclose(): poll, the deadline
        # the failure path
        deadline = time.monotonic() + DUE
        while not (self.scope is not None and self.scope._closed):  # Private
            assert time.monotonic() < deadline, "the scope never closed"
            time.sleep(0.001)
        return task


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


def test_a_pool_in_front_bounds_the_scope(rt: Runtime) -> None:
    """Pool(scope, n): at most n at once, and close() still stops them all."""
    scope = Scope(rt)
    pool = Pool(scope, 1)
    entered = threading.Event()
    task = pool.spawn(parked, entered)
    assert entered.wait(DUE)
    assert pool.try_spawn(parked, threading.Event()) is None
    assert scope.close(DUE)
    assert task.wait(0) is True


class Entering:
    """Spawns through *spawner*, saying first that a spawn is under way."""

    def __init__(self, spawner: Pool) -> None:
        self.spawner = spawner
        self.entered = threading.Event()

    def spawn(self, fn: Any, *args: Any, **kwargs: Any) -> Task:
        self.entered.set()
        return self.spawner.spawn(fn, *args, **kwargs)


def test_a_spawn_waiting_behind_the_scope_is_freed_by_close(rt: Runtime) -> None:
    """A Pool behind the scope: a spawn waits for a slot a scope task holds.
    close() cancels that task first, which frees the slot: the spawn ends, its
    task is cancelled, and the close is done."""
    spawner = Entering(Pool(rt, 1))
    scope = Scope(spawner)
    (first,) = started(scope, 1)
    spawner.entered.clear()
    late: list[Task] = []
    spawning = threading.Thread(
        target=lambda: late.append(scope.spawn(parked, threading.Event()))
    )
    spawning.start()
    assert spawner.entered.wait(DUE)
    assert scope.close(DUE) is True
    spawning.join(DUE)
    assert not spawning.is_alive()
    assert first.wait(0) is True and late[0].wait(DUE) is True


class TestSelfCloseBehindAPool:
    """A Pool behind the scope: a spawn waits for the slot of the very task
    that closes the scope. The close refuses at once, so the task ends and
    frees the slot, rather than wait for a spawn that waits for it."""

    def _queued_behind(self, rt: Runtime, member: Any) -> tuple[Task, Any]:
        """Start *member* in the pool's one slot, then queue a spawn behind
        it; returns the member and the queued spawn's thread."""
        spawner = Entering(Pool(rt, 1))
        scope = Scope(spawner)
        go = threading.Event()
        task = scope.spawn(member, scope, go)
        spawner.entered.clear()
        queued = threading.Thread(target=scope.spawn, args=(parked, threading.Event()))
        queued.start()
        assert spawner.entered.wait(DUE)
        go.set()
        return task, queued

    def test_aclose(self, rt: Runtime) -> None:
        async def member(scope: Scope, go: threading.Event) -> bool:
            await rt_wait(go)
            return await scope.aclose()

        task, queued = self._queued_behind(rt, member)
        with pytest.raises(RuntimeError, match="cannot wait for itself"):
            task.wait(DUE)
        queued.join(DUE)
        assert not queued.is_alive()

    def test_close(self, rt: Runtime) -> None:
        def member(scope: Scope, go: threading.Event) -> bool:
            assert go.wait(DUE)
            return scope.close()

        task, queued = self._queued_behind(rt, member)
        with pytest.raises(RuntimeError, match="cannot wait for itself"):
            task.wait(DUE)
        queued.join(DUE)
        assert not queued.is_alive()


def test_aclose_leaves_the_loop_running_while_a_spawn_is_under_way(
    rt: Runtime,
) -> None:
    """The loop releases a spawn that aclose() waits behind: it was not held."""
    spawner = HeldSpawner(rt)
    scope = Scope(spawner)
    entered = threading.Event()
    spawning = threading.Thread(target=scope.spawn, args=(parked, entered))
    spawning.start()
    assert spawner.entered.wait(DUE)

    async def owner() -> bool:
        closing = asyncio.ensure_future(scope.aclose(DUE))
        await asyncio.sleep(0)  # aclose() starts, and waits behind the spawn
        spawner.release.set()
        return await closing

    assert rt.spawn(owner).wait(DUE * 2)
    spawning.join(DUE)
    assert not spawning.is_alive()
    assert spawner.released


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
