# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns. At most *limit* of the
tasks spawned through it run at once; spawn() never waits: one past the limit
is pending until a slot frees. The task is the spawner's own."""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    After,
    Chan,
    Group,
    Pool,
    PoolFullError,
    Promise,
    Runtime,
    Scheduler,
    Scope,
    Spawner,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    this_task,
)
from appinfra.runtime.core.process import _ProcessTask
from appinfra.runtime.core.task import _Task
from appinfra.runtime.core.thread import _ThreadTask
from appinfra.runtime.gated import Gated
from appinfra.runtime.pool import _COMPACT_MIN
from tests.helpers.crash import crash
from tests.helpers.interleave import Round, rounds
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

    def test_two_slots_that_free_together_go_in_spawn_order(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The thread that frees the first is held as it gives it to a task."""
        entered, leave = threading.Event(), threading.Event()
        launched: list[str] = []
        when_returned = Task._when_returned

        class Records(Gated):
            def _gate(self, task: Task, go: Callable[[], None]) -> None:
                launched.append(task.name)
                go()

        def holds(task: Task, fn: Callable[[], None]) -> None:
            if task.name == "one":
                entered.set()
                leave.wait(DUE)
            when_returned(task, fn)

        pool = Pool(Records(rt), 2)
        first, second = hold(pool), hold(pool)
        tasks = [pool.spawn(double, 1, name=name) for name in ("one", "two")]
        launched.clear()
        monkeypatch.setattr(Task, "_when_returned", holds)  # Private
        first.cancel()
        assert entered.wait(DUE)
        assert second.cancel().join(DUE)
        leave.set()
        assert [task.wait(DUE) for task in tasks] == [2, 2]
        assert launched == ["one", "two"]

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


def this_task_waits() -> None:
    """Run until stopped. Module level: a worker imports it."""
    this_task().stop.wait()


def sees_its_stop() -> bool:
    """Wait for this task's stop; True if it came."""
    return this_task().stop.wait(DUE * 2)


async def adouble(n: int) -> int:
    return n * 2


class HoldsLaunch(Gated):
    """A gate behind a pool: holds the thread that launches the task "held"."""

    def __init__(self, spawner: Spawner) -> None:
        super().__init__(spawner)
        self.entered, self.leave = threading.Event(), threading.Event()

    def _gate(self, task: Task, go: Callable[[], None]) -> None:
        if task.name == "held":
            self.entered.set()
            self.leave.wait(DUE)
        go()


async def athis_task_waits() -> None:
    await this_task().stop.stopped()


def with_slots_not_launched(
    pool: Pool,
    limit: int,
    behind: HoldsLaunch,
    fn: Callable[[], Any] = this_task_waits,
) -> list[Task]:
    """Tasks of *fn* spawned through *pool* that have all but one of the *limit*
    slots in front of *behind*: launched after the one in the last slot, held."""
    running = [hold(pool) for _ in range(limit)]
    pool.spawn(this_task_waits, name="held")
    tasks = [pool.spawn(fn) for _ in range(limit - 1)]
    running[0].cancel()
    assert behind.entered.wait(DUE)
    assert all(task.cancel().join(DUE) for task in running[1:])
    return tasks


class TestCapacity:
    """At most so many wait: past them spawn() raises, and never blocks."""

    @pytest.mark.parametrize("capacity", [0, 2])
    def test_past_it_a_spawn_raises(self, rt: Runtime, capacity: int) -> None:
        """And leaves nothing of the task, in its scope or on its done Chan."""
        pool, scope = Pool(rt, 2, capacity), Scope(rt)
        running = [hold(pool), hold(pool)]
        waiting = [pool.spawn(double, n) for n in range(capacity)]
        done: Chan[TaskDone] = Chan(None)
        with pytest.raises(PoolFullError, match=f"limit=2, capacity={capacity}"):
            pool.spawn(double, 1, done=done, scope=scope)
        assert scope.tasks == () and scope.cancel().join(DUE)
        assert all(task.cancel().join(DUE) for task in running)
        assert [task.wait(DUE) for task in waiting] == [n * 2 for n in range(capacity)]
        assert pool.spawn(double, 21).wait(DUE) == 42
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)

    def test_on_the_loop_it_raises_as_well(self, rt: Runtime) -> None:
        pool = Pool(rt, 1, capacity=0)

        async def spawns() -> None:  # it holds the one slot itself
            pool.spawn(double, 1)

        with pytest.raises(PoolFullError):
            pool.spawn(spawns).wait(DUE)

    @pytest.mark.parametrize("fn", [double, adouble])
    @pytest.mark.parametrize("ending", [Task.cancel, Task.kill])
    def test_a_waiting_one_that_is_stopped_leaves_its_place(
        self, rt: Runtime, ending: Callable[[Task], Task], fn: Callable[..., Any]
    ) -> None:
        pool = Pool(rt, 1, capacity=1)
        first, waiting = hold(pool), pool.spawn(fn, 1)
        for _ in range(3):
            with pytest.raises(PoolFullError):
                pool.spawn(double, 1)
            assert ending(waiting).join(DUE)
            waiting = pool.spawn(fn, 21)
        first.cancel()
        assert waiting.wait(DUE) == 42

    def test_a_waiting_one_that_starts_leaves_its_place(self, rt: Runtime) -> None:
        pool = Pool(rt, 1, capacity=1)
        first, held = hold(pool), Held()
        second = pool.spawn(held)
        first.cancel()
        assert held.entered.wait(DUE)
        third = pool.spawn(double, 21)
        with pytest.raises(PoolFullError):
            pool.spawn(double, 1)
        second.cancel()
        assert third.wait(DUE) == 42

    def test_a_slot_that_frees_as_a_task_comes_to_wait_is_its(
        self, rt: Runtime
    ) -> None:
        """It has its place, but is not in the queue yet: the slot finds none
        to go to, and the task must, or it would wait for good."""
        pool = Pool(rt, 1, capacity=1)
        first = hold(pool)

        class Slow(Group):
            def _join(self, task: Task, go: Callable[[], None]) -> None:
                assert first.cancel().join(DUE)  # between the two
                super()._join(task, go)

        assert Slow(pool).spawn(double, 21).wait(DUE) == 42
        assert not pool._placed  # Private: its place too is free again

    def test_a_slot_back_as_another_is_passed_on_counts(self, rt: Runtime) -> None:
        """The thread that passes slots on is held as it launches a task."""
        behind = HoldsLaunch(rt)
        pool = Pool(behind, 2, capacity=1)
        first, second = hold(pool), hold(pool)
        held = pool.spawn(double, 1, name="held")
        first.cancel()
        assert behind.entered.wait(DUE)
        assert second.cancel().join(DUE)
        pool.spawn(this_task_waits)  # the slot of the second
        waiting = pool.spawn(double, 21)
        with pytest.raises(PoolFullError):
            pool.spawn(double, 1)
        behind.leave.set()
        assert held.wait(DUE) == 2 and waiting.wait(DUE) == 42

    @pytest.mark.parametrize("ending", [Task.cancel, Task.kill])
    def test_one_stopped_with_a_slot_and_not_launched_yet_leaves_it(
        self, rt: Runtime, ending: Callable[[Task], Task]
    ) -> None:
        behind = HoldsLaunch(rt)
        pool = Pool(behind, 2, capacity=2)
        (task,) = with_slots_not_launched(pool, 2, behind)
        assert pool.spawn(double, 1).cancel().join(DUE)  # passed over
        waiting = [pool.spawn(double, n) for n in range(2)]
        with pytest.raises(PoolFullError):
            pool.spawn(double, 1)
        assert ending(task).join(DUE)
        waiting.append(pool.spawn(double, 2))  # the first of them has the slot
        with pytest.raises(PoolFullError):
            pool.spawn(double, 1)
        behind.leave.set()
        assert [task.wait(DUE) for task in waiting] == [0, 2, 4]
        # Private: no slot came back twice; the one whose launch was held has one
        assert pool._free == 1 and not pool._slotless

    def test_a_group_goes_on_without_one_refused(self, rt: Runtime) -> None:
        pool = Pool(rt, 1, capacity=1)
        first, g = hold(pool), Group(pool)
        g.spawn(double, 21)
        with pytest.raises(PoolFullError):
            g.spawn(double, 1)
        first.cancel()
        assert g.wait(DUE) == [42]

    def test_tasks_that_spawn_into_their_own_full_pool_do_not_wait(
        self, rt: Runtime
    ) -> None:
        """With no place to wait in, what would wait for good raises."""
        pool = Pool(rt, 2, capacity=0)
        both = threading.Barrier(2)

        def spawns_into_its_pool() -> int:
            both.wait(DUE)  # the other holds its slot too
            try:
                result: int = pool.spawn(double, 21).wait(DUE)
            finally:
                both.wait(DUE)
            return result

        for holder in [pool.spawn(spawns_into_its_pool) for _ in range(2)]:
            with pytest.raises(PoolFullError):
                holder.wait(DUE)

    def test_whatever_comes_and_goes_a_task_still_runs(self, rt: Runtime) -> None:
        """No slot and no place is lost, and no thread waits for another."""

        def scenario(round: Round) -> None:
            pool = Pool(rt, 2, capacity=2)
            behind = Pool(pool, 3)  # what it lets go may find the pool full

            def spawns() -> None:
                for n in range(8):
                    through = round.rng.choice((pool, behind))
                    with contextlib.suppress(PoolFullError):
                        task = through.spawn(round.rng.choice((double, adouble)), n)
                        round.jitter()
                        round.rng.choice((Task.alive, Task.cancel, Task.kill))(task)
                        tasks.append(task)

            tasks: list[Task] = []
            for _ in range(4):
                round.actor(spawns)
            round.run()
            assert all(task.join(DUE) for task in tasks)
            assert behind.spawn(double, 21).wait(DUE) == 42
            assert not pool._placed and not pool._pending  # Private

        rt.spawn(adouble, 1).wait(DUE)  # its loop's thread runs: no round's own
        rounds(scenario, 50)


class TestFullBehindAGate:
    """A task that comes to a full pool from a gate in front ends with the error."""

    @pytest.mark.parametrize("fn", [double, adouble, "isolated", "scheduled"])
    def test_whatever_it_runs_as(self, rt: Runtime, fn: Any) -> None:
        """Once, never placed, and leaving nothing that a shutdown waits for."""
        rt.spawn(adouble, 1).wait(DUE)  # its loop runs: a join() asks it
        on: Spawner = Scheduler(rt) if fn == "scheduled" else rt
        target = Target.ISOLATED if fn == "isolated" else None
        pool, go = Pool(on, 1, capacity=0), Promise[None]()
        pool.spawn(this_task_waits)
        done: Chan[TaskDone] = Chan(None)
        call = double if isinstance(fn, str) else fn
        task = After(pool, go).spawn(call, 1, done=done, target=target)
        go.settle(None)
        with pytest.raises(PoolFullError, match="limit=1, capacity=0"):
            task.wait(DUE)
        with pytest.raises(PoolFullError):
            task.wait_accepted(0)
        assert task._t.join(DUE)  # Private: what the runtime's end waits for
        task.kill()
        assert isinstance(done.recv(timeout=DUE).error, PoolFullError)
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)

    def test_a_pool_in_front_passes_its_slot_on(self, rt: Runtime) -> None:
        """One a pool lets go at once is no different; its slot is not lost."""
        pool = Pool(rt, 1, capacity=0)
        front = Pool(pool, 1)
        first = hold(pool)
        for _ in range(3):
            with pytest.raises(PoolFullError):
                front.spawn(double, 1).wait(DUE)
        assert first.cancel().join(DUE)
        assert front.spawn(double, 21).wait(DUE) == 42

    @pytest.mark.parametrize("fn", [double, adouble, "isolated"])
    def test_a_kill_as_it_is_refused_ends_it_once(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch, fn: Any
    ) -> None:
        """The kill lands after the task left the pending ones and before the
        refusal ends it: whichever ends it first, it ends once, and in full."""
        rt.spawn(adouble, 1).wait(DUE)  # its loop runs: a join() asks it
        target = Target.ISOLATED if fn == "isolated" else None
        pool, done = Pool(rt, 1, capacity=0), Chan[TaskDone](None)
        hold(pool)
        never_called = _Task._never_called

        def killed_first(t: _Task) -> bool:
            Task._of(rt, t).kill()
            return never_called(t)

        monkeypatch.setattr(_Task, "_never_called", killed_first)  # Private
        call = double if fn == "isolated" else fn
        task = Pool(pool, 1).spawn(call, 1, done=done, target=target)
        assert task.join(DUE)
        assert task._t.join(DUE)  # Private: what the runtime's end waits for
        assert isinstance(done.recv(timeout=DUE).error, StoppedError)
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)

    def test_a_group_with_a_limit_fails(self, rt: Runtime) -> None:
        """Its limit is a pool in front of the full one."""
        pool = Pool(rt, 1, capacity=0)
        hold(pool)
        g = Group(pool, limit=1)
        with pytest.raises(PoolFullError):
            g.spawn(double, 1).wait(DUE)
        with pytest.raises(PoolFullError):
            g.wait(DUE)


class TestRoomBehindAGate:
    """A pool refuses none of a gate in front that lets go no more than it takes."""

    @pytest.mark.parametrize("fn", [double, adouble])
    @pytest.mark.parametrize("limit, capacity", [(1, 0), (2, 2)])
    def test_of_a_pool(
        self, rt: Runtime, limit: int, capacity: int, fn: Callable[..., Any]
    ) -> None:
        """Its slot is back before the one in front passes its own on."""
        front, go = Pool(Pool(rt, limit, capacity), limit + capacity), threading.Event()
        first = [front.spawn(go.wait, DUE) for _ in range(limit + capacity)]
        pending = [front.spawn(fn, n) for n in range(6)]
        go.set()
        assert all(task.wait(DUE) for task in first)
        assert [task.wait(DUE) for task in pending] == [n * 2 for n in range(6)]

    def test_of_a_pool_with_tasks_cancelled(self, rt: Runtime) -> None:
        """Those that have a slot behind, and are not launched yet."""
        behind = HoldsLaunch(rt)
        front = Pool(Pool(behind, 3, capacity=3), 6)
        tasks = with_slots_not_launched(front, 3, behind)
        others = [front.spawn(double, n) for n in range(6)]
        assert all(task.cancel().join(DUE) for task in tasks)
        behind.leave.set()
        assert [task.wait(DUE) for task in others] == [n * 2 for n in range(6)]

    @pytest.mark.parametrize("ending", [Task.cancel, Task.kill])
    def test_of_a_full_pool_with_tasks_stopped(
        self, rt: Runtime, ending: Callable[[Task], Task]
    ) -> None:
        """Coroutines, which come to the pool behind before the loop ends them."""
        behind = HoldsLaunch(Pool(rt, 3, capacity=0))
        front = Pool(behind, 3, capacity=3)
        tasks = with_slots_not_launched(front, 3, behind, athis_task_waits)
        entered, leave = threading.Event(), threading.Event()

        async def holds_the_loop() -> None:
            entered.set()
            leave.wait(DUE)

        rt.spawn(holds_the_loop)
        assert entered.wait(DUE)
        for task in tasks:
            ending(task)
        others = [front.spawn(double, n) for n in range(4)]  # the last finds it full
        behind.leave.set()
        try:
            assert [task.wait(DUE) for task in others] == [0, 2, 4, 6]
        finally:
            leave.set()

    def test_of_a_group(self, rt: Runtime) -> None:
        g, go = Group(Pool(rt, 2, capacity=0), limit=2), threading.Event()
        for _ in range(6):
            g.spawn(go.wait, DUE)
        go.set()
        assert g.wait(DUE) == [True] * 6


# What only the context a task was spawned in holds
_HELD: contextvars.ContextVar[object] = contextvars.ContextVar("held")


class SpawnsAtItsEnd:
    """An object whose finalizer spawns through *pool*."""

    def __init__(self, pool: Pool, ran: Chan[None]) -> None:
        self._pool, self._ran = pool, ran

    def __del__(self) -> None:
        self._pool.spawn(self._ran.send, None)


class TestItsLock:
    """No task is let go of under it: what that finalizes may use the pool."""

    def test_a_cancel_of_one_not_launched_yet_takes_it_not(self, rt: Runtime) -> None:
        """It may come from a finalizer, on a thread that has the lock."""
        behind = HoldsLaunch(rt)
        pool = Pool(behind, 2, capacity=2)
        (task,) = with_slots_not_launched(pool, 2, behind)

        def cancels() -> None:
            with pool._lock:  # Private
                task.cancel()

        thread = threading.Thread(target=cancels, daemon=True)
        thread.start()
        thread.join(DUE)
        behind.leave.set()
        assert not thread.is_alive()
        assert pool.spawn(double, 21).wait(DUE) == 42

    @pytest.mark.parametrize("dropped", [_COMPACT_MIN, 2], ids=["compact", "launch"])
    def test_a_finalizer_of_a_dropped_task_spawns_through_the_pool(
        self, rt: Runtime, dropped: int
    ) -> None:
        """Cancelled tasks leave the queue as it grows, or as a slot frees;
        with one goes the last reference to its context."""
        pool, ran = Pool(rt, 1), Chan[None](None)
        first = hold(pool)

        def spawns_a_cancelled_one() -> None:
            _HELD.set(SpawnsAtItsEnd(pool, ran))
            pool.spawn(double, 1).cancel()

        def drops_them() -> None:
            contextvars.Context().run(spawns_a_cancelled_one)
            for _ in range(dropped):
                pool.spawn(double, 1).cancel()
            first.cancel()

        # A thread of its own: with the lock held it would wait for itself
        threading.Thread(target=drops_them, daemon=True).start()
        ran.recv(timeout=DUE)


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
