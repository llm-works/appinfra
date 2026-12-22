# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns. At most *limit* of the
tasks spawned through it run at once; spawn() never waits: one past the limit
is pending until a slot frees. The task is the spawner's own."""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    Group,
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
from appinfra.runtime.core.process import _ProcessTask
from appinfra.runtime.core.thread import _ThreadTask
from appinfra.runtime.pool import _COMPACT_MIN
from tests.helpers.crash import crash
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import Finalized, local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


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
    cancelled: it holds that slot."""
    held = Held()
    task = pool.spawn(held)
    assert held.entered.wait(DUE)
    return task


def pending(task: Task) -> bool:
    """True while *task* waits for a slot: not placed, and not ended."""
    try:
        task.wait_accepted(0)
    except TimeoutError:
        return task.alive()
    return False


class Refusing:
    """A spawner whose spawn() fails."""

    def spawn(self, fn: Callable[..., Any], *args: Any, **options: Any) -> Task:
        raise RuntimeError("refused to spawn")


class HandsOff:
    """A spawner that has *rt* spawn the task on another thread."""

    def __init__(self, rt: Runtime) -> None:
        self._rt = rt
        self.spawned: list[Task] = []

    def spawn(self, fn: Callable[..., Any], *args: Any, **options: Any) -> Task:
        thread = threading.Thread(
            target=lambda: self.spawned.append(self._rt.spawn(fn, *args, **options))
        )
        thread.start()
        thread.join(DUE)
        return self.spawned[-1]


class TestLimit:
    def test_a_limit_below_one_is_refused(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="limit"):
            Pool(rt, 0)

    def test_at_most_limit_tasks_run_at_once(self, rt: Runtime) -> None:
        pool = Pool(rt, 2)
        first, second = hold(pool), hold(pool)
        third = pool.spawn(double, 21)
        assert pending(third)
        first.cancel()
        assert third.wait(DUE) == 42
        second.cancel()

    def test_no_more_than_limit_ever_run_at_once(self, rt: Runtime) -> None:
        """Many short tasks through a small pool: each waits for a slot,
        which comes back as a task ends."""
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


class TestPending:
    def test_pending_tasks_run_in_spawn_order(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        first = hold(pool)
        ran: list[int] = []
        tasks = [pool.spawn(ran.append, n) for n in range(5)]
        assert all(pending(task) for task in tasks)
        first.cancel()
        for task in tasks:
            task.wait(DUE)
        assert ran == [0, 1, 2, 3, 4]

    def test_on_the_loop_it_spawns(self, rt: Runtime) -> None:
        """It never waits, so a coroutine calls it as any caller does."""
        pool = Pool(rt, 1)

        async def spawns() -> int:
            return await pool.spawn(double, 21)

        assert rt.spawn(spawns).wait(DUE) == 42

    def test_a_cancelled_one_ends_at_once_and_takes_no_slot(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        first = hold(pool)
        called = threading.Event()
        task = pool.spawn(called.set).cancel()
        with pytest.raises(StoppedError):
            task.wait(0)
        assert first.alive()
        after = pool.spawn(double, 21)
        first.cancel()
        assert after.wait(DUE) == 42
        assert not called.is_set()

    def test_a_killed_one_ends_at_once_and_takes_no_slot(self, rt: Runtime) -> None:
        pool = Pool(rt, 1)
        first = hold(pool)
        called = threading.Event()
        task = pool.spawn(called.set).kill()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert first.alive() and not task.lost
        after = pool.spawn(double, 21)
        first.cancel()
        assert after.wait(DUE) == 42
        assert not called.is_set()

    def test_cancelled_ones_are_not_kept_while_the_slots_are_held(
        self, rt: Runtime
    ) -> None:
        """A pending task cancelled is dropped from the pool's queue before a
        slot frees; the live ones keep their place."""
        pool = Pool(rt, 1)
        first = hold(pool)
        for _ in range(1000):
            pool.spawn(double, 1).cancel()
        assert len(pool._pending) <= _COMPACT_MIN  # Private
        after = pool.spawn(double, 21)
        first.cancel()
        assert after.wait(DUE) == 42

    def test_a_cancelled_coroutine_ends_without_its_call_and_takes_no_slot(
        self, rt: Runtime
    ) -> None:
        """A loop task ends on the loop's next turn, not before cancel() returns."""
        pool = Pool(rt, 1)
        first = hold(pool)
        called = threading.Event()

        async def sets() -> None:
            called.set()

        task = pool.spawn(sets).cancel()
        assert task.join(DUE)
        with pytest.raises(StoppedError):
            task.wait(0)
        assert first.alive()
        after = pool.spawn(double, 21)
        first.cancel()
        assert after.wait(DUE) == 42
        assert not called.is_set()

    def test_shutdown_ends_one_without_its_call(self) -> None:
        rt = Runtime(quiet_lg(), local_config())
        rt.start()
        pool = Pool(rt, 1)
        first = hold(pool)
        called = threading.Event()
        task = pool.spawn(called.set)
        rt.cancel(DUE).join()
        assert not task.alive() and not first.alive()
        with pytest.raises(StoppedError):
            task.wait(0)
        assert not called.is_set()

    @pytest.mark.parametrize("target", [Target.LOCAL, Target.ISOLATED])
    @pytest.mark.parametrize("ending", ["reached", "killed", "shutdown"])
    def test_one_stopped_is_discarded_not_launched(
        self, monkeypatch: pytest.MonkeyPatch, target: Target, ending: str
    ) -> None:
        """Its stop set, a pending task ends where it is: no thread or child
        is started for it."""
        rt = Runtime(quiet_lg(), local_config())
        rt.start()
        pool = Pool(rt, 1)
        first = hold(pool)
        launched: list[int] = []
        kind = _ProcessTask if target is Target.ISOLATED else _ThreadTask
        launch = kind.launch

        def counted(t: Any) -> None:
            launched.append(t.id)
            launch(t)

        monkeypatch.setattr(kind, "launch", counted)  # Private: what starts it
        tasks = [pool.spawn(os.getpid, target=target) for _ in range(3)]
        if ending == "reached":
            for task in tasks:
                task.cancel()
            first.cancel()
        elif ending == "killed":
            for task in tasks:
                task.kill()
        rt.cancel(DUE).join()
        for task in tasks:
            with pytest.raises(StoppedError):
                task.wait(0)
        assert launched == []

    def test_one_whose_discard_fails_still_ends_stopped(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As a stopped loop refuses a task: the runtime ends it itself, once,
        a later kill included."""
        pool = Pool(rt, 1)
        first = hold(pool)
        refused: list[int] = []

        def refuses(t: _ThreadTask) -> None:
            refused.append(t.id)
            raise RuntimeError("cannot discard")

        # Before the cancel: it discards the pending task at once
        monkeypatch.setattr(_ThreadTask, "discard", refuses)  # Private
        done: Chan[TaskDone] = Chan(None)
        task = pool.spawn(double, 21, done=done).cancel()
        first.cancel()
        assert task.join(DUE)
        assert refused == [task.id]
        task.kill()
        assert isinstance(done.recv(timeout=DUE).error, StoppedError)
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)

    def test_a_kill_as_its_discard_fails_ends_it_once(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The kill lands after the task left the pending ones and before the
        failed discard ends it: whichever ends it first, it ends once."""
        pool = Pool(rt, 1)
        first = hold(pool)
        spawned: list[Task] = []

        def killed_then_refuses(_: _ThreadTask) -> None:
            spawned[0].kill()
            raise RuntimeError("cannot discard")

        monkeypatch.setattr(_ThreadTask, "discard", killed_then_refuses)  # Private
        done: Chan[TaskDone] = Chan(None)
        spawned.append(pool.spawn(double, 21, done=done))
        spawned[0].cancel()
        first.cancel()
        assert spawned[0].join(DUE)
        assert isinstance(done.recv(timeout=DUE).error, StoppedError)
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)

    def test_its_arguments_are_freed_past_the_start_lock(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When its discard fails: a finalizer the release of its arguments
        runs may start or kill a task, and the lock that takes is free by
        then."""
        pool = Pool(rt, 1)
        first = hold(pool)
        seen: list[bool] = []

        def refuses(_: _ThreadTask) -> None:
            raise RuntimeError("cannot discard")

        monkeypatch.setattr(_ThreadTask, "discard", refuses)  # Private
        task = pool.spawn(print, Finalized(seen)).cancel()
        first.cancel()
        assert task.join(DUE)
        assert seen == [False]

    def test_one_that_fails_to_launch_ends_with_the_error(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its spawn() has returned: the error ends the task instead, once, a
        later kill included, and the slot goes on to the next."""
        pool = Pool(rt, 1)
        first = hold(pool)
        done: Chan[TaskDone] = Chan(None)
        task = pool.spawn(double, 21, done=done)

        def refuses(_: Any) -> None:
            raise RuntimeError("cannot launch")

        launch = rt._launch  # Private: what launches a registered task
        monkeypatch.setattr(rt, "_launch", refuses)
        first.cancel()
        assert task.join(DUE)
        task.kill()
        assert "cannot launch" in str(done.recv(timeout=DUE).error)
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)
        monkeypatch.setattr(rt, "_launch", launch)
        assert pool.spawn(double, 4).wait(DUE) == 8

    def test_what_its_task_spawns_is_not_bounded(self, rt: Runtime) -> None:
        """pool.spawn(f) bounds f, not what f spawns: with its one slot held
        by the parent, the child runs."""

        def parent() -> int:
            child: int = this_task().spawn(double, 21).wait(DUE)
            return child

        assert Pool(rt, 1).spawn(parent).wait(DUE) == 42

    def test_tasks_holding_every_slot_that_spawn_into_it_wait(
        self, rt: Runtime
    ) -> None:
        """Each holds its slot while what it spawned into the pool is pending:
        none frees, and the pool does nothing about it. The waits are the
        tasks' own: one stopped frees its slot for those pending."""
        pool = Pool(rt, 2)
        subs: Chan[Task] = Chan(None)
        both_hold: Chan[None] = Chan(None)

        async def spawns_into_its_pool() -> int:
            await both_hold.arecv(timeout=DUE)  # the other holds its slot too
            sub = pool.spawn(double, 21)
            await subs.asend(sub)
            result: int = await sub  # a cancel interrupts it here
            return result

        holders = [pool.spawn(spawns_into_its_pool) for _ in range(2)]
        for _ in holders:
            both_hold.send(None)
        assert all(pending(subs.recv(timeout=DUE)) for _ in holders)
        holders[0].cancel()
        with pytest.raises(StoppedError):
            holders[0].wait(DUE)
        assert holders[1].wait(DUE) == 42

    def test_a_spawner_that_fails_raises_and_takes_no_slot(self) -> None:
        """Each call reaches the spawner: none was kept for a task that never
        began."""
        pool = Pool(Refusing(), 1)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="refused to spawn"):
                pool.spawn(double, 1)

    @pytest.mark.parametrize(
        "make",
        [lambda s: Pool(s, 1), lambda s: Group(s, 1)],
        ids=["pool", "group"],
    )
    def test_a_spawner_that_spawns_outside_its_call_is_refused(
        self, rt: Runtime, make: Callable[[HandsOff], Pool | Group]
    ) -> None:
        """Its task passes no gate: neither bound nor joined, it is an error,
        and the task, launched already, is stopped."""
        hands_off = HandsOff(rt)
        with pytest.raises(RuntimeError, match="outside its spawn"):
            make(hands_off).spawn(sees_its_stop)
        (task,) = hands_off.spawned
        # Its thread or the stop, whichever comes first: it saw its stop and
        # ended, or its call never began
        with contextlib.suppress(StoppedError):
            assert task.wait(DUE) is True


def sees_its_stop() -> bool:
    """Wait for this task's stop; True if it came."""
    return this_task().stop.wait(DUE * 2)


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
        second = pool.spawn(double, 21)
        assert pending(second)
        process = task.process
        assert process is not None
        crash(process)
        assert second.wait(DUE) == 42

    def test_derive_lg_is_passed_on(self, rt: Runtime) -> None:
        """In front of the runtime, and of this_task()."""

        async def parent() -> str:
            return await Pool(this_task(), 1).spawn(lg_name, derive_lg="nested")

        spawned = Pool(rt, 1).spawn(lg_name, derive_lg="spawned").wait(DUE)
        assert spawned.endswith("/spawned")
        assert rt.spawn(parent).wait(DUE).endswith("/nested")

    def test_in_a_scope_of_this_task_its_tasks_stop_with_the_caller(
        self, rt: Runtime
    ) -> None:
        """The calling task owns the scope they are in: the caller's cancel
        stops them, also once it has ended."""
        held = Held()

        def parent() -> Task:
            child = Pool(rt, 2).spawn(held, scope=Scope(this_task()))
            assert held.entered.wait(DUE)
            return child

        caller = rt.spawn(parent)
        child = caller.wait(DUE)
        caller.cancel()
        assert child.wait(DUE) is True
