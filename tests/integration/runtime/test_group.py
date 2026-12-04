# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together. Their results come
back in spawn order, at most limit run at once, and the first failure stops
the rest."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Group,
    Runtime,
    StoppedError,
    Task,
    TaskContext,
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


def double(n: int) -> int:
    return n * 2


async def adouble(n: int) -> int:
    return n * 2


def fails() -> None:
    raise ValueError("boom")


class Refusing:
    """A spawner that refuses to start double(), raising *error*, and starts
    the rest on *rt*."""

    def __init__(self, rt: Runtime, error: BaseException | None = None) -> None:
        self._rt = rt
        self._error = ValueError("refused") if error is None else error

    def spawn(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Task:
        if fn is double:
            raise self._error
        return self._rt.spawn(fn, *args, **kwargs)


def stopped_context(rt: Runtime) -> TaskContext:
    """this_task() of a task that was cancelled: what it spawns starts with
    its token stopped, so the runtime skips the call."""
    held: list[TaskContext] = []
    got = threading.Event()

    def hold() -> None:
        held.append(this_task())
        got.set()
        this_task().token.wait(DUE)

    task = rt.spawn(hold)
    assert got.wait(DUE)
    task.cancel()
    with contextlib.suppress(StoppedError):
        task.wait(timeout=DUE)
    return held[0]


def spawn_off_thread(g: Group) -> threading.Thread:
    """g.spawn(double, 1) on a thread of its own; what it raises lands in
    the thread's *raised* list."""
    raised: list[BaseException] = []

    def call() -> None:
        try:
            g.spawn(double, 1)
        except BaseException as e:
            raised.append(e)

    # A daemon: a spawn() that never returns must not hold the process
    thread = threading.Thread(target=call, daemon=True)
    thread.raised = raised  # type: ignore[attr-defined]
    thread.start()
    return thread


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

    def test_tasks_take_the_group_name_unless_spawn_names_them(
        self, rt: Runtime
    ) -> None:
        def own_name() -> str | None:
            return this_task().name

        g = Group(rt, name="batch")
        g.spawn(own_name)
        g.spawn(own_name, name="own")
        assert g.wait(timeout=DUE) == ["batch", "own"]

    def test_a_waited_group_takes_no_more_tasks(self, rt: Runtime) -> None:
        g = Group(rt)
        g.wait(timeout=DUE)
        with pytest.raises(RuntimeError, match="waited"):
            g.spawn(double, 1)


class TestLimit:
    def test_a_full_group_refuses_try_spawn_until_a_slot_frees(
        self, rt: Runtime
    ) -> None:
        release = threading.Event()
        g = Group(rt, limit=1)
        g.spawn(release.wait, DUE)
        assert g.try_spawn(double, 1) is False
        release.set()
        # The slot frees as the first task's end is seen: spawn() waits for it
        g.spawn(double, 2)
        assert g.wait(timeout=DUE) == [True, 4]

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

    def test_a_closed_full_group_refuses_spawns_at_once(self, rt: Runtime) -> None:
        """Once waited for, a group refuses a task without waiting for a
        slot: the slot frees only when a task ends, which may be never."""
        release = threading.Event()
        g = Group(rt, limit=1)
        g.spawn(release.wait)  # holds the slot until released, below
        try:
            with pytest.raises(TimeoutError):
                g.wait(timeout=0)
            with pytest.raises(RuntimeError, match="waited"):
                g.try_spawn(double, 1)
            thread = spawn_off_thread(g)
            thread.join(DUE)
            assert [type(e) for e in thread.raised] == [RuntimeError]  # type: ignore[attr-defined]
        finally:
            release.set()

    def test_a_spawn_waiting_for_a_slot_is_refused_as_the_group_closes(
        self, rt: Runtime
    ) -> None:
        release = threading.Event()
        g = Group(rt, limit=1)
        g.spawn(release.wait)  # holds the slot until released, below
        try:
            # It waits for the slot, or reaches the group closed: refused both ways
            thread = spawn_off_thread(g)
            with pytest.raises(TimeoutError):
                g.wait(timeout=0)
            thread.join(DUE)
            assert [type(e) for e in thread.raised] == [RuntimeError]  # type: ignore[attr-defined]
        finally:
            release.set()

    def test_a_spawn_waiting_for_a_slot_ends_when_the_group_task_never_ran(
        self, rt: Runtime
    ) -> None:
        """On a spawner already stopped, nothing frees a slot: a spawn()
        waiting for one ends with StoppedError instead of waiting forever.

        The skipped task's end lands a moment after Group() returns: while
        the slot is free, a spawn() may take it or see that end, either
        picked at random. Once the slot is taken, the next can only end on
        the end."""
        g = Group(stopped_context(rt), limit=1)
        raised: list[type[BaseException]] = []

        def fill_then_spawn() -> None:
            while True:
                with contextlib.suppress(StoppedError):
                    g.spawn(double, 1)
                    break
            try:
                g.spawn(double, 1)
            except BaseException as e:
                raised.append(type(e))

        # A daemon: a spawn() that never returns must not hold the process
        thread = threading.Thread(target=fill_then_spawn, daemon=True)
        thread.start()
        thread.join(DUE)
        assert raised == [StoppedError]

    def test_a_spawn_waiting_for_a_slot_ends_when_the_group_is_stopped(
        self, rt: Runtime
    ) -> None:
        """The group's task stopped with its caller, a member still running:
        a spawn() from elsewhere waiting for its slot ends with StoppedError."""
        release = threading.Event()
        made: list[Group] = []
        ready = threading.Event()

        def caller() -> None:
            g = Group(this_task(), limit=1)
            g.spawn(release.wait)  # holds the slot until released, below
            made.append(g)
            ready.set()
            this_task().token.wait(DUE)

        task = rt.spawn(caller)
        try:
            assert ready.wait(DUE)
            task.cancel()
            with contextlib.suppress(StoppedError):
                task.wait(timeout=DUE)
            thread = spawn_off_thread(made[0])
            thread.join(DUE)
            assert [type(e) for e in thread.raised] == [StoppedError]  # type: ignore[attr-defined]
        finally:
            release.set()

    def test_a_limit_below_one_is_refused(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="limit"):
            Group(rt, limit=0)


class TestFailure:
    def test_the_first_error_stops_the_rest_and_wait_raises_it(
        self, rt: Runtime
    ) -> None:
        stopped = threading.Event()

        def until_stopped() -> None:
            if this_task().token.wait(DUE):
                stopped.set()

        g = Group(rt)
        g.spawn(until_stopped)
        g.spawn(fails)
        # The other task is stopped as the failure is seen, before wait()
        assert stopped.wait(DUE)
        with pytest.raises(ValueError, match="boom"):
            g.wait(timeout=DUE)

    def test_a_failed_group_refuses_new_tasks(self, rt: Runtime) -> None:
        g = Group(rt)
        g.spawn(fails)
        with pytest.raises(ValueError):
            g.wait(timeout=DUE)
        with pytest.raises(RuntimeError, match="waited"):
            g.spawn(double, 1)

    def test_a_stopped_caller_stops_the_group(self, rt: Runtime) -> None:
        """The tasks derive from the spawning task's token: a stop of the
        caller reaches them, and its wait() ends with StoppedError."""
        started = threading.Event()
        stopped = threading.Event()
        raised: list[BaseException] = []

        def until_stopped() -> None:
            started.set()
            if this_task().token.wait(DUE):
                stopped.set()

        def caller() -> None:
            g = Group(this_task())
            g.spawn(until_stopped)
            try:
                g.wait(timeout=DUE)
            except BaseException as e:
                raised.append(e)

        task = rt.spawn(caller)
        # spawn() asks the group's task to start it: running once it says so
        assert started.wait(DUE)
        task.cancel()
        task.wait(timeout=DUE)
        assert stopped.wait(DUE)
        assert len(raised) == 1 and isinstance(raised[0], StoppedError)

    def test_wait_times_out_while_a_task_runs(self, rt: Runtime) -> None:
        release = threading.Event()
        g = Group(rt)
        g.spawn(release.wait, DUE)
        try:
            with pytest.raises(TimeoutError):
                g.wait(timeout=0)
        finally:
            release.set()

    def test_a_stopped_group_waits_for_a_task_that_ignores_its_stop(
        self, rt: Runtime
    ) -> None:
        """The group's task stopped with its caller while a member, blocked
        on something else, kept running: wait() from elsewhere still waits
        for that member, as for every task."""
        release = threading.Event()
        started = threading.Event()
        ended = threading.Event()
        made: list[Group] = []

        def ignores_stop() -> None:
            started.set()
            release.wait(DUE)
            ended.set()

        def caller() -> None:
            g = Group(this_task())
            g.spawn(ignores_stop)
            made.append(g)
            this_task().token.wait(DUE)

        task = rt.spawn(caller)
        try:
            assert started.wait(DUE)
            task.cancel()
            with contextlib.suppress(StoppedError):
                task.wait(timeout=DUE)
            with pytest.raises(TimeoutError):
                made[0].wait(timeout=0)
            release.set()
            with pytest.raises(StoppedError):
                made[0].wait(timeout=DUE)
            assert ended.is_set()
        finally:
            release.set()

    def test_a_stopped_group_raises_the_error_a_task_failed_with(
        self, rt: Runtime
    ) -> None:
        """The group's task stopped with its caller, a member still running
        then fails: wait() from elsewhere raises the member's error, not the
        stop."""
        release = threading.Event()
        started = threading.Event()
        made: list[Group] = []

        def fails_late() -> None:
            started.set()
            release.wait(DUE)
            raise ValueError("late")

        def caller() -> None:
            g = Group(this_task())
            g.spawn(fails_late)
            made.append(g)
            this_task().token.wait(DUE)

        task = rt.spawn(caller)
        try:
            assert started.wait(DUE)
            task.cancel()
            with contextlib.suppress(StoppedError):
                task.wait(timeout=DUE)
            release.set()
            with pytest.raises(ValueError, match="late"):
                made[0].wait(timeout=DUE)
        finally:
            release.set()

    def test_a_group_whose_own_task_never_runs_ends_its_wait(self, rt: Runtime) -> None:
        """On a spawner already stopped, the runtime skips the group's own
        task: wait() ends with StoppedError instead of waiting for it."""
        g = Group(stopped_context(rt))
        with pytest.raises(StoppedError):
            g.wait(timeout=DUE)

    def test_a_task_that_cannot_start_fails_the_group_at_wait(
        self, rt: Runtime
    ) -> None:
        """The group's own task starts the tasks: spawn() only asks it to,
        so a start that fails is the group's error, as a task's would be."""
        g = Group(Refusing(rt))
        g.spawn(double, 1)
        with pytest.raises(ValueError, match="refused"):
            g.wait(timeout=DUE)

    def test_a_start_failing_beyond_exception_is_the_group_error(
        self, rt: Runtime
    ) -> None:
        g = Group(Refusing(rt, SystemExit(3)))
        g.spawn(double, 1)
        with pytest.raises(SystemExit):
            g.wait(timeout=DUE)


class TestConcurrentCallers:
    def test_spawns_racing_wait_are_each_waited_for_or_refused(
        self, rt: Runtime
    ) -> None:
        """Threads spawn while wait() runs: a spawn that returns is in the
        results wait() gives, one refused raises; none is lost between."""
        for _ in range(ROUNDS):
            g = Group(rt)
            go = threading.Event()
            accepted: list[list[int]] = [[] for _ in range(4)]

            def spawner(n: int) -> None:
                assert go.wait(DUE)
                try:
                    g.spawn(double, n)
                except RuntimeError:
                    return
                accepted[n].append(n * 2)

            threads = [threading.Thread(target=spawner, args=(n,)) for n in range(4)]
            for thread in threads:
                thread.start()
            go.set()
            results = g.wait(timeout=DUE)
            for thread in threads:
                thread.join(DUE)
            assert sorted(results) == sorted(sum(accepted, []))
