# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together. Their results come
back in spawn order, at most limit run at once, and the first failure cancels
the rest."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Group,
    Runtime,
    Scope,
    StoppedError,
    Target,
    Task,
    this_task,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.service.runner import wait_until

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


def double(n: int) -> int:
    return n * 2


async def adouble(n: int) -> int:
    return n * 2


def fails() -> None:
    raise ValueError("boom")


async def afails() -> None:
    raise ValueError("boom")


def until_stopped() -> bool:
    return this_task().token.wait(DUE)


def until_stopped_after(entered: threading.Event) -> bool:
    """Signal *entered*, then wait for the task's stop."""
    entered.set()
    return this_task().token.wait(DUE)


class Refusing:
    """A spawner that refuses to start anything."""

    def spawn(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Task:
        raise ValueError("refused")


class TestResults:
    def test_wait_gives_the_results_in_spawn_order(self, rt: Runtime) -> None:
        g = Group(rt)
        for n in range(20):
            g.spawn(double, n)
        assert g.wait(timeout=DUE) == [n * 2 for n in range(20)]

    def test_async_functions_run_on_the_loop(self, rt: Runtime) -> None:
        g = Group(rt)
        for n in range(5):
            g.spawn(adouble, n)
        assert g.wait(timeout=DUE) == [0, 2, 4, 6, 8]

    def test_an_empty_group_waits_for_nothing(self, rt: Runtime) -> None:
        assert Group(rt).wait(timeout=DUE) == []

    def test_a_process_task_returns_its_result(self, rt: Runtime) -> None:
        g = Group(rt)
        g.spawn(double, 21, target=Target.ISOLATED)
        assert g.wait(timeout=DUE) == [42]

    def test_spawn_returns_the_spawners_task(self, rt: Runtime) -> None:
        task = Group(rt).spawn(double, 21)
        assert isinstance(task, Task) and task.wait(DUE) == 42

    def test_tasks_take_the_group_name_unless_spawn_names_them(
        self, rt: Runtime
    ) -> None:
        def own_name() -> str | None:
            return this_task().name

        g = Group(rt, name="batch")
        g.spawn(own_name)
        g.spawn(own_name, name="own")
        assert g.wait(timeout=DUE) == ["batch", "own"]

    def test_a_task_logs_under_its_derive_lg(self, rt: Runtime) -> None:
        def lg_name() -> str:
            return this_task().lg.name

        g = Group(rt)
        g.spawn(lg_name, derive_lg="fetch")
        assert g.wait(timeout=DUE)[0].endswith("/fetch")

    def test_a_group_waited_for_takes_more_tasks(self, rt: Runtime) -> None:
        """A later wait() gives every task's result, the earlier ones too."""
        g = Group(rt)
        g.spawn(double, 1)
        assert g.wait(timeout=DUE) == [2]
        g.spawn(double, 2)
        assert g.wait(timeout=DUE) == [2, 4]

    def test_wait_times_out_while_a_task_runs(self, rt: Runtime) -> None:
        release = threading.Event()
        g = Group(rt)
        g.spawn(release.wait, DUE)
        try:
            with pytest.raises(TimeoutError):
                g.wait(timeout=0)
        finally:
            release.set()
        assert g.wait(timeout=DUE) == [True]


class TestLimit:
    def test_a_full_group_refuses_try_spawn_until_a_slot_frees(
        self, rt: Runtime
    ) -> None:
        release = threading.Event()
        g = Group(rt, limit=1)
        g.spawn(release.wait, DUE)
        assert g.try_spawn(double, 1) is None
        release.set()
        # The slot frees as the first task ends: spawn() waits for it
        g.spawn(double, 2)
        assert g.wait(timeout=DUE) == [True, 4]

    def test_without_a_limit_try_spawn_always_spawns(self, rt: Runtime) -> None:
        g = Group(rt)
        assert g.try_spawn(double, 1) is not None
        assert g.wait(timeout=DUE) == [2]

    def test_no_more_than_limit_tasks_run_at_once(self, rt: Runtime) -> None:
        lock = threading.Lock()
        running = 0
        most = 0

        def counted(n: int) -> int:
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
            with lock:
                running -= 1
            return n

        g = Group(rt, limit=3)
        for n in range(30):
            g.spawn(counted, n)
        assert g.wait(timeout=DUE) == list(range(30))
        assert most <= 3

    def test_a_limit_below_one_is_refused(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="limit"):
            Group(rt, limit=0)


class TestFailure:
    @pytest.mark.parametrize(
        ("fn", "target"),
        [(fails, Target.LOCAL), (afails, Target.LOCAL), (fails, Target.ISOLATED)],
    )
    def test_the_first_error_cancels_the_rest_and_wait_raises_it(
        self, rt: Runtime, fn: Callable[..., Any], target: Target
    ) -> None:
        """Whatever the failing task runs as: a thread, the loop, a process."""
        g = Group(rt)
        entered = threading.Event()
        other = g.spawn(until_stopped_after, entered)
        # Running before the failure: a thread task stopped before it starts skips its function
        assert entered.wait(DUE)
        g.spawn(fn, target=target)
        # The other task is cancelled as the failure ends, before any wait()
        assert other.wait(DUE) is True
        with pytest.raises(ValueError, match="boom"):
            g.wait(timeout=DUE)

    def test_each_wait_raises_the_error_as_the_task_ended_with_it(
        self, rt: Runtime
    ) -> None:
        """Waited for again, a failed group raises the same error with the
        same traceback: one raise does not pile onto the last."""

        def frames(e: BaseException) -> int:
            tb, count = e.__traceback__, 0
            while tb is not None:
                tb, count = tb.tb_next, count + 1
            return count

        g = Group(rt)
        g.spawn(fails)
        with pytest.raises(ValueError) as first:
            g.wait(timeout=DUE)
        depth = frames(first.value)
        with pytest.raises(ValueError) as second:
            g.wait(timeout=DUE)
        assert second.value is first.value
        assert frames(second.value) == depth

    def test_a_failed_group_refuses_new_tasks(self, rt: Runtime) -> None:
        g = Group(rt)
        assert g.spawn(fails).join(DUE)
        with pytest.raises(RuntimeError, match="failed"):
            g.spawn(double, 1)

    def test_a_task_spawned_as_the_group_fails_is_cancelled(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The failure lands between spawn()'s check and the task joining the
        group: it is cancelled as the tasks already running were."""
        g = Group(rt)
        assert g.spawn(fails).join(DUE)
        monkeypatch.setattr(g, "_check", lambda: None)  # Private: as the race has it
        late = g.spawn(until_stopped)
        # StoppedError if stopped before it ran: a thread task skips its function then
        with contextlib.suppress(StoppedError):
            assert late.wait(DUE) is True  # it ran, and saw the stop

    def test_a_spawn_waiting_for_a_slot_is_refused_once_the_group_fails(
        self, rt: Runtime
    ) -> None:
        """The slot frees as the failing task ends: the waiting spawn() takes
        it, sees the failure, gives the slot back, and starts nothing."""
        release = threading.Event()
        ran: list[int] = []

        def fails_on_release() -> None:
            assert release.wait(DUE)
            raise ValueError("boom")

        g = Group(rt, limit=1)
        g.spawn(fails_on_release)
        raised: list[BaseException] = []

        def spawns() -> None:
            try:
                g.spawn(ran.append, 1)
            except BaseException as e:
                raised.append(e)

        waiter = threading.Thread(target=spawns)
        waiter.start()
        try:
            # Private: the spawn() waits for the pool's slot
            assert wait_until(lambda: len(g._pool._slots._receivers) == 1, DUE)
        finally:
            release.set()
        waiter.join(DUE)
        assert not waiter.is_alive()
        assert [type(e) for e in raised] == [RuntimeError]
        assert ran == []
        assert len(g._pool._slots) == 1  # Private: the slot went back

    def test_a_failure_is_recorded_before_its_slot_frees(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The slot wakes a waiting spawn(), whose check must see the failure
        already: the group's end hook runs before the pool's."""
        g = Group(rt, limit=1)
        pool = g._pool  # Private: the gate in front of the spawner
        assert pool is not None
        seen: list[Task | None] = []
        free = pool._free  # Private: called as a task's slot goes back

        def records() -> None:
            seen.append(g._first_failed())  # Private: what the waiter's check sees
            free()

        release = threading.Event()

        def fails_on_release() -> None:  # still running as both hooks register
            assert release.wait(DUE)
            raise ValueError("boom")

        monkeypatch.setattr(pool, "_free", records)
        task = g.spawn(fails_on_release)
        release.set()
        assert task.join(DUE)
        assert seen == [task]

    def test_a_failure_as_the_hooks_register_is_recorded_before_its_slot_frees(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The task's function has returned, its end hooks have not run yet."""
        g = Group(rt, limit=1)
        pool = g._pool  # Private: the gate in front of the spawner
        assert pool is not None
        seen: list[Task | None] = []
        free, report, spawn = pool._free, rt._report_end, rt.spawn  # Private
        ending, registered = threading.Event(), threading.Event()

        def records() -> None:
            seen.append(g._first_failed())  # Private: what the waiter's check sees
            free()

        def reports_once_registered(t: Any) -> None:
            ending.set()
            registered.wait(DUE)
            report(t)

        def spawns_until_ending(*args: Any, **kwargs: Any) -> Task:
            task = spawn(*args, **kwargs)
            assert ending.wait(DUE)
            return task

        monkeypatch.setattr(pool, "_free", records)
        monkeypatch.setattr(rt, "_report_end", reports_once_registered)
        monkeypatch.setattr(rt, "spawn", spawns_until_ending)
        try:
            task = g.spawn(fails)
        finally:
            registered.set()
        assert task.join(DUE)
        assert seen == [task]

    def test_only_the_first_failure_cancels_the_others(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Failures after the first have nothing left to cancel: the first
        cancelled the tasks spawned until then, spawn() any later one."""
        count = 5
        started = threading.Semaphore(0)
        release = threading.Event()
        cancels: list[Task] = []
        cancel = Task.cancel

        def counted(task: Task) -> Task:
            cancels.append(task)
            return cancel(task)

        def fails_on_release() -> None:  # ignores its stop: fails on release
            started.release()
            assert release.wait(DUE)
            raise ValueError("boom")

        monkeypatch.setattr(Task, "cancel", counted)
        g = Group(rt)
        try:
            for _ in range(count):
                g.spawn(fails_on_release)
            for _ in range(count):
                assert started.acquire(timeout=DUE)
        finally:
            release.set()
        with pytest.raises(ValueError, match="boom"):
            g.wait(timeout=DUE)
        assert len(cancels) == count - 1

    def test_a_task_the_spawner_refuses_fails_the_spawn(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="refused"):
            Group(Refusing()).spawn(double, 1)  # type: ignore[arg-type]

    def test_a_stopped_caller_stops_a_group_on_its_scope(self, rt: Runtime) -> None:
        """On a Scope of the calling task the tasks derive from its token: a
        stop of the caller reaches them. The wait gives what they end with:
        here a member's own StoppedError."""
        started = threading.Event()
        raised: list[BaseException] = []

        async def parked() -> None:
            started.set()
            await this_task().token.stopped()
            raise StoppedError("stopped")

        def caller() -> None:
            g = Group(Scope(this_task()))
            g.spawn(parked)
            try:
                g.wait(timeout=DUE)
            except BaseException as e:
                raised.append(e)

        task = rt.spawn(caller)
        assert started.wait(DUE)
        task.cancel()
        task.wait(timeout=DUE)
        assert len(raised) == 1 and isinstance(raised[0], StoppedError)

    def test_a_stopped_caller_does_not_stop_a_group_on_this_task(
        self, rt: Runtime
    ) -> None:
        """Its tasks are peers of the caller: its stop does not reach them."""
        started, release = threading.Event(), threading.Event()
        stopped: list[bool] = []

        def member() -> None:
            started.set()
            release.wait(DUE)
            stopped.append(this_task().token.is_set())

        def caller() -> list[None]:
            g = Group(this_task())
            g.spawn(member)
            assert this_task().token.wait(DUE)
            release.set()
            return g.wait(timeout=DUE)

        task = rt.spawn(caller)
        assert started.wait(DUE)
        task.cancel().wait(timeout=DUE)
        assert stopped == [False]

    def test_a_stopped_callers_wait_gives_what_the_members_return(
        self, rt: Runtime
    ) -> None:
        """wait() joins the tasks, as Task.wait() does: the caller's stop
        does not end it. A member that returns on that stop is a result."""
        started = threading.Event()

        def returns_on_stop() -> str:
            started.set()
            assert this_task().token.wait(DUE)
            return "stopped"

        def caller() -> list[str]:
            g = Group(Scope(this_task()))
            g.spawn(returns_on_stop)
            return g.wait(timeout=DUE)

        task = rt.spawn(caller)
        assert started.wait(DUE)
        assert task.cancel().wait(timeout=DUE) == ["stopped"]


class TestInACoroutine:
    def test_aspawn_and_await_give_the_results(self, rt: Runtime) -> None:
        async def caller() -> list[int]:
            g = Group(this_task(), limit=2)
            for n in range(6):
                await g.aspawn(adouble, n)
            return await g

        assert rt.spawn(caller).wait(DUE) == [0, 2, 4, 6, 8, 10]

    def test_asyncio_wait_for_bounds_an_await_and_the_group_runs_on(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A wait parked in a member's ajoin() is timed out: the member runs
        on, and a later await gives its result."""
        release = threading.Event()
        parked: list[asyncio.Event] = []
        ajoin = Task.ajoin

        async def signals(task: Task, timeout: float | None = None) -> bool:
            parked[0].set()
            return await ajoin(task, timeout)

        async def caller() -> list[bool]:
            parked.append(asyncio.Event())
            g = Group(this_task())
            g.spawn(release.wait, DUE)
            waiter = asyncio.ensure_future(g)
            await parked[0].wait()
            # Started already, so the timeout cancels it where it is parked,
            # as a positive one does once it runs out
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(waiter, 0)
            release.set()
            return await g

        monkeypatch.setattr(Task, "ajoin", signals)
        try:
            assert rt.spawn(caller).wait(DUE) == [True]
        finally:
            release.set()

    def test_an_awaited_group_raises_its_first_error(self, rt: Runtime) -> None:
        async def caller() -> None:
            g = Group(this_task())
            await g.aspawn(afails)
            await g

        with pytest.raises(ValueError, match="boom"):
            rt.spawn(caller).wait(DUE)

    def test_wait_is_refused_while_a_task_runs(self, rt: Runtime) -> None:
        """It would block the loop, as a task's wait() would: await the group."""
        release = threading.Event()

        async def caller() -> None:
            g = Group(this_task())
            g.spawn(release.wait, DUE)
            g.wait(timeout=DUE)

        try:
            with pytest.raises(RuntimeError, match="would block the event loop"):
                rt.spawn(caller).wait(DUE)
        finally:
            release.set()


class TestConcurrentCallers:
    def test_a_spawn_racing_wait_is_waited_for_by_it_or_the_next(
        self, rt: Runtime
    ) -> None:
        """Threads spawn while wait() runs: no task is lost between them."""
        for _ in range(ROUNDS):
            g = Group(rt)
            go = threading.Event()

            def spawner(n: int, g: Group = g, go: threading.Event = go) -> None:
                assert go.wait(DUE)
                g.spawn(double, n)

            threads = [threading.Thread(target=spawner, args=(n,)) for n in range(4)]
            for thread in threads:
                thread.start()
            go.set()
            first = g.wait(timeout=DUE)
            for thread in threads:
                thread.join(DUE)
            final = g.wait(timeout=DUE)
            assert sorted(final) == [0, 2, 4, 6]
            # Both in spawn order: the first wait gave the first tasks, none skipped
            assert first == final[: len(first)]

    def test_a_failure_landing_after_the_snapshot_waits_for_its_siblings(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tasks spawned and failed right after the wait read the group: the
        wait either ends before them or raises once all have ended, never with
        a sibling still running."""
        g = Group(rt)
        entered, release = threading.Event(), threading.Event()

        def held() -> None:  # ignores its stop: ends on release only
            entered.set()
            assert release.wait(DUE)

        snapshot = g._snapshot  # Private: the wait's read of the group

        def spawns_after(*args: Any) -> Any:
            seen = snapshot(*args)
            if not entered.is_set():
                g.spawn(held)
                assert entered.wait(DUE)
                assert g.spawn(fails).join(DUE)
            return seen

        monkeypatch.setattr(g, "_snapshot", spawns_after)
        try:
            try:
                assert g.wait(timeout=DUE) == []  # ended before them
            except ValueError:
                sibling = g._tasks[0]  # Private: the held task
                assert sibling.join(0), "raised with a sibling still running"
        finally:
            release.set()
