# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns. At most *limit* of the
tasks spawned through it run at once; the task is the spawner's own, and its
slot comes back when it has ended."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    Pool,
    Runtime,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    this_task,
)
from tests.helpers.crash import crash
from tests.helpers.lg import quiet_lg
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg())
    runtime.start()
    yield runtime
    runtime.shutdown()


def double(n: int) -> int:
    return n * 2


def lg_name() -> str:
    return this_task().lg.name


def parks(report: Chan[int]) -> None:
    """Reports its pid, then waits for its stop. Module level: a process
    imports it."""
    report.send(os.getpid())
    this_task().stop.wait()


class Held:
    """A function that runs until its stop, and notes that it has begun."""

    def __init__(self) -> None:
        self.entered = threading.Event()

    def __call__(self) -> bool:
        self.entered.set()
        return this_task().stop.wait(DUE)


def hold(pool: Pool) -> Task:
    """A task spawned through *pool*, which has a slot free, running until
    cancelled: it holds that slot. By try_spawn(), which an async test may
    call as well."""
    held = Held()
    task = pool.try_spawn(held)
    assert task is not None
    assert held.entered.wait(DUE)
    return task


def freed(task: Task) -> None:
    """Wait until the slot of *task* is back: the pool's own hook on its end,
    registered first, has run by the time this one does."""
    ended = threading.Event()
    task._when_ended(ended.set)  # Private: the runtime's hook on a task's end
    assert ended.wait(DUE)


def waiting(pool: Pool, spawners: int = 1) -> bool:
    """Wait until *spawners* calls wait for a slot of *pool*; nothing signals
    that, so it is polled for."""
    return wait_until(lambda: len(pool._slots._receivers) == spawners, DUE)  # Private


class Refusing:
    """A spawner whose spawn() fails."""

    def spawn(self, fn: Callable[..., Any], *args: Any, **options: Any) -> Task:
        raise RuntimeError("refused to spawn")


class EmptySpawner:
    """A spawner that is falsey, as one counting its tasks is with none; its
    spawn() fails, saying it was the one called."""

    def __len__(self) -> int:
        return 0

    def spawn(self, fn: Callable[..., Any], *args: Any, **options: Any) -> Task:
        raise RuntimeError("spawned on that spawner")


class TestLimit:
    def test_a_limit_below_one_is_refused(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="limit"):
            Pool(rt, 0)

    def test_at_most_limit_tasks_run_at_once(self, rt: Runtime) -> None:
        pool = Pool(rt, 2)
        first, second = hold(pool), hold(pool)
        assert pool.try_spawn(double, 21) is None
        first.cancel()
        freed(first)
        third = pool.try_spawn(double, 21)
        assert third is not None
        assert third.wait(DUE) == 42
        second.cancel()

    def test_a_refused_try_spawn_takes_no_slot(self, rt: Runtime) -> None:
        """Refused twice, a pool of one slot still has its one once the task
        holding it has ended: and no more than one."""
        pool = Pool(rt, 1)
        first = hold(pool)
        assert pool.try_spawn(double, 1) is None
        assert pool.try_spawn(double, 1) is None
        first.cancel()
        freed(first)
        second = hold(pool)
        assert pool.try_spawn(double, 1) is None
        second.cancel()

    def test_no_more_than_limit_ever_run_at_once(self, rt: Runtime) -> None:
        """Many short tasks through a small pool: each spawn() waits for a
        slot, which comes back as a task ends."""
        pool = Pool(rt, 3)
        lock = threading.Lock()
        running, most = 0, 0

        def counted(n: int) -> int:
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
            with lock:
                running -= 1
            return n * 2

        tasks = [pool.spawn(counted, n) for n in range(100)]
        assert [task.wait(DUE) for task in tasks] == [n * 2 for n in range(100)]
        assert 1 <= most <= 3


class TestSpawn:
    def test_it_waits_for_a_slot(self, rt: Runtime) -> None:
        """The slot is the first task's: spawn() returns once that gives it
        back, as it ends."""
        pool = Pool(rt, 1)
        first = hold(pool)

        def spawns() -> tuple[bool, int]:
            task = pool.spawn(double, 21)
            # The slot comes back just before the task is seen as ended
            first.join(DUE)
            return first.alive(), task.wait(DUE)

        spawner = rt.spawn(spawns)
        assert waiting(pool)
        first.cancel()
        assert spawner.wait(DUE) == (False, 42)

    def test_waiting_ends_when_its_caller_is_stopped(self, rt: Runtime) -> None:
        """And it took no slot: the pool has its one, and no more."""
        pool = Pool(rt, 1)
        first = hold(pool)
        spawner = rt.spawn(pool.spawn, double, 21)
        assert waiting(pool)
        spawner.cancel()
        with pytest.raises(StoppedError):
            spawner.wait(DUE)
        first.cancel()
        freed(first)
        second = hold(pool)
        assert pool.try_spawn(double, 1) is None
        second.cancel()

    def test_tasks_holding_every_slot_that_spawn_into_it_wait(
        self, rt: Runtime
    ) -> None:
        """Each holds its slot while it waits for one more: none frees, and
        the pool does nothing about it; try_spawn() refuses meanwhile. The
        waits are the tasks' own: one stopped gives its slot to the other."""
        pool = Pool(rt, 2)
        both_hold = threading.Event()

        def spawns_into_its_pool() -> int:
            assert both_hold.wait(DUE)
            sub: Task = pool.spawn(double, 21)
            result: int = sub.wait(DUE)
            return result

        holders = [pool.spawn(spawns_into_its_pool) for _ in range(2)]
        both_hold.set()
        assert waiting(pool, spawners=2)
        assert pool.try_spawn(double, 1) is None
        holders[0].cancel()
        with pytest.raises(StoppedError):
            holders[0].wait(DUE)
        assert holders[1].wait(DUE) == 42

    def test_on_the_loop_it_is_refused(self, rt: Runtime) -> None:
        """It may wait, which would block every task on the loop; nothing is
        taken for the refusal."""
        pool = Pool(rt, 1)

        async def spawns() -> None:
            pool.spawn(double, 21)

        with pytest.raises(RuntimeError, match="aspawn"):
            rt.spawn(spawns).wait(DUE)
        task = pool.try_spawn(double, 21)
        assert task is not None
        assert task.wait(DUE) == 42

    def test_a_spawner_that_fails_gives_the_slot_back(self) -> None:
        """One slot, and each call reaches the spawner: none was kept for a
        task that never began."""
        pool = Pool(Refusing(), 1)
        with pytest.raises(RuntimeError, match="refused to spawn"):
            pool.spawn(double, 1)
        with pytest.raises(RuntimeError, match="refused to spawn"):
            pool.try_spawn(double, 1)
        with pytest.raises(RuntimeError, match="refused to spawn"):
            pool.spawn(double, 1)

    def test_a_falsey_spawner_named_by_on_is_used(self) -> None:
        """on= names the spawner whatever its truth value: one with no tasks,
        whose len() is 0, is used, not the pool's own."""
        pool = Pool(Refusing(), 1)
        with pytest.raises(RuntimeError, match="spawned on that spawner"):
            pool.try_spawn(double, 1, on=EmptySpawner())


class TestTrySpawn:
    def test_on_the_loop_it_spawns(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)

        async def spawns() -> int:
            task = pool.try_spawn(double, 21)
            assert task is not None
            return await task

        assert rt.spawn(spawns).wait(DUE) == 42


class TestAspawn:
    def test_it_waits_for_a_slot_on_the_loop(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        first = hold(pool)

        async def spawns() -> tuple[bool, int]:
            task = await pool.aspawn(double, 21)
            # The slot comes back just before the task is seen as ended
            await first.ajoin(DUE)
            return first.alive(), await task

        spawner = rt.spawn(spawns)
        assert waiting(pool)
        first.cancel()
        assert spawner.wait(DUE) == (False, 42)

    @pytest.mark.asyncio
    async def test_cancelled_it_takes_no_slot(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        first = hold(pool)
        spawning = asyncio.ensure_future(pool.aspawn(double, 21))
        for _ in range(3):
            await asyncio.sleep(0)  # the aspawn is waiting by now
        assert len(pool._slots._receivers) == 1  # Private
        spawning.cancel()
        with pytest.raises(asyncio.CancelledError):
            await spawning
        first.cancel()
        freed(first)
        second = hold(pool)
        assert pool.try_spawn(double, 1) is None
        second.cancel()

    @pytest.mark.asyncio
    async def test_cancelled_with_a_slot_handed_over_it_gives_it_back(
        self, rt: Runtime
    ) -> None:
        """The slot came to the waiting aspawn(), which is cancelled before
        its loop resumed it: no task was spawned for the slot, so it is free."""
        pool = Pool(rt, 1)
        first = hold(pool)
        spawning = asyncio.ensure_future(pool.aspawn(double, 21))
        for _ in range(3):
            await asyncio.sleep(0)  # the aspawn is waiting by now
        assert waiting(pool)
        first.cancel()
        # Polled without yielding to this loop: the slot is handed over, and
        # the wake of the aspawn stays queued behind the cancel
        assert waiting(pool, 0)
        spawning.cancel()
        with pytest.raises(asyncio.CancelledError):
            await spawning
        task = pool.try_spawn(double, 21)
        assert task is not None
        assert await task == 42

    @pytest.mark.asyncio
    async def test_a_spawner_that_fails_gives_the_slot_back(self) -> None:
        pool = Pool(Refusing(), 1)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="refused to spawn"):
                # Bounded: a slot kept by the first would have the second
                # wait for one that no task gives back
                await asyncio.wait_for(pool.aspawn(double, 1), DUE)


class TestTheTask:
    """What spawn() returns is the spawner's Task, as its own spawn() gives it."""

    def test_its_name_and_done_chan_reach_the_spawner(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        done: Chan[TaskDone] = Chan(None)
        task = pool.spawn(double, 21, name="fetch", done=done)
        assert task.name == "fetch"
        end = done.recv(timeout=DUE)
        assert (end.task_id, end.name, end.result) == (task.id, "fetch", 42)

    def test_a_process_task_is_spawned_as_one(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        task = pool.spawn(os.getpid, target=Target.ISOLATED)
        assert task.kind is TaskKind.PROCESS
        assert task.wait(DUE) != os.getpid()

    def test_a_killed_process_gives_its_slot_back(self, rt: Runtime) -> None:
        """No code of the function's runs as it is killed: the runtime sees
        the end, and the slot comes back through it."""
        pool = Pool(rt, 1)
        report: Chan[int] = Chan(None)
        task = pool.spawn(parks, report, target=Target.ISOLATED)
        assert report.recv(timeout=DUE) != os.getpid()
        assert pool.try_spawn(double, 1) is None
        process = task.process
        assert process is not None
        crash(process)
        freed(task)
        second = pool.try_spawn(double, 21)
        assert second is not None
        assert second.wait(DUE) == 42

    def test_each_way_to_spawn_passes_derive_lg_on(self, rt: Runtime) -> None:
        """spawn(), try_spawn() and aspawn(), in front of this_task()."""

        async def parent() -> list[str]:
            pool = Pool(this_task(), 3)
            tried = pool.try_spawn(lg_name, derive_lg="tried")
            assert tried is not None
            awaited = await pool.aspawn(lg_name, derive_lg="awaited")
            return [await tried, await awaited]

        spawned = Pool(rt, 1).spawn(lg_name, derive_lg="spawned").wait(DUE)
        assert spawned.endswith("/spawned")
        tried, awaited = rt.spawn(parent).wait(DUE)
        assert tried.endswith("/tried") and awaited.endswith("/awaited")

    def test_in_front_of_a_scope_of_this_task_its_tasks_stop_with_the_caller(
        self, rt: Runtime
    ) -> None:
        """The calling task owns the scope they are in: the caller's end
        stops them."""
        held = Held()

        def parent() -> Task:
            child = Pool(Scope(this_task()), 2).spawn(held)
            assert held.entered.wait(DUE)
            return child

        child = rt.spawn(parent).wait(DUE)
        assert child.wait(DUE) is True
