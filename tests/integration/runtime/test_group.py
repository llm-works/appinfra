# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together. Their results come
back in spawn order, at most limit run at once, and the first failure cancels
the rest."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import Group, Runtime, StoppedError, Task, this_task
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
        g.spawn(double, 21, process=True)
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
        ("fn", "process"), [(fails, False), (afails, False), (fails, True)]
    )
    def test_the_first_error_cancels_the_rest_and_wait_raises_it(
        self, rt: Runtime, fn: Callable[..., Any], process: bool
    ) -> None:
        """Whatever the failing task runs as: a thread, the loop, a process."""
        g = Group(rt)
        other = g.spawn(until_stopped)
        g.spawn(fn, process=process)
        # The other task is cancelled as the failure ends, before any wait()
        assert other.wait(DUE) is True
        with pytest.raises(ValueError, match="boom"):
            g.wait(timeout=DUE)

    def test_a_failed_group_refuses_new_tasks(self, rt: Runtime) -> None:
        g = Group(rt)
        g.spawn(fails).join(DUE)
        with pytest.raises(RuntimeError, match="failed"):
            g.spawn(double, 1)

    def test_a_task_spawned_as_the_group_fails_is_cancelled(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The failure lands between spawn()'s check and the task joining the
        group: it is cancelled as the tasks already running were."""
        g = Group(rt)
        g.spawn(fails).join(DUE)
        monkeypatch.setattr(g, "_check", lambda: None)  # Private: as the race has it
        late = g.spawn(until_stopped)
        assert late.wait(DUE) is True

    def test_a_task_the_spawner_refuses_fails_the_spawn(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="refused"):
            Group(Refusing()).spawn(double, 1)  # type: ignore[arg-type]

    def test_a_stopped_caller_stops_the_group(self, rt: Runtime) -> None:
        """The tasks derive from the spawning task's token: a stop of the
        caller reaches them, and its wait() ends with StoppedError."""
        started = threading.Event()
        raised: list[BaseException] = []

        async def parked() -> None:
            started.set()
            await this_task().token.stopped()
            raise StoppedError("stopped")

        def caller() -> None:
            g = Group(this_task())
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


class TestInACoroutine:
    def test_aspawn_and_await_give_the_results(self, rt: Runtime) -> None:
        async def caller() -> list[int]:
            g = Group(this_task(), limit=2)
            for n in range(6):
                await g.aspawn(adouble, n)
            return await g

        assert rt.spawn(caller).wait(DUE) == [0, 2, 4, 6, 8, 10]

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
            assert set(first) <= {0, 2, 4, 6}
            assert sorted(g.wait(timeout=DUE)) == [0, 2, 4, 6]
