# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Task contract: one set of assertions over every way to get a Task, on
the runtime or through a Scheduler, in a process of its own or not, for a
plain function and an async one. Each way gives the same observable result."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    Pool,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    Task,
    TaskDone,
    this_task,
)

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0

# The ways to get a Task: where it runs, and the kind of function it runs. An
# async function on the runtime with process=True is not among them:
# Runtime.spawn() refuses it
WAYS = [
    ("runtime", "sync"),
    ("runtime", "async"),
    ("runtime-process", "sync"),
    ("scheduler", "sync"),
    ("scheduler", "async"),
    ("scheduler-process", "sync"),
    ("scheduler-process", "async"),
]


# -- what the tasks run: module level, so a process imports them -------------
#
# Each reports "running", which its test waits for before it cancels. An async
# one may still be in that send as the cancel reaches it: the send is inside
# what handles the cancel, so it does the same wherever the cancel lands.


def cooperative(report: Chan[Any]) -> None:
    """Runs until stopped, then reports it is stopping, its last act."""
    report.send("running")
    this_task().token.wait()
    report.send("stopping")  # unbounded: a send never waits, stopped or not


async def acooperative(report: Chan[Any]) -> None:
    """Parks until cancelled, then reports it is stopping, its last act."""
    try:
        await report.asend("running")
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        await report.asend("stopping")
        raise


def returns_stopped(report: Chan[Any]) -> str:
    """Runs until stopped, then returns a value."""
    report.send("running")
    this_task().token.wait()
    return "finished"


async def areturns_stopped(report: Chan[Any]) -> str:
    """Parks until cancelled, catches the cancel and returns a value."""
    with contextlib.suppress(asyncio.CancelledError):
        await report.asend("running")
        await asyncio.Event().wait()
    return "finished"


def ends_on_stop(report: Chan[Any]) -> None:
    """Waits on a channel nothing sends to: its stop ends the wait, with
    StoppedError, which ends the function."""
    report.send("running")
    Chan[None](0).recv()


async def aends_on_stop(report: Chan[Any]) -> None:
    """Parks until cancelled, and lets the cancel end it."""
    await report.asend("running")
    await asyncio.Event().wait()


def fails_stopping(report: Chan[Any]) -> None:
    """Runs until stopped, then fails with an error of its own."""
    report.send("running")
    this_task().token.wait()
    raise ValueError("failed while stopping")


async def afails_stopping(report: Chan[Any]) -> None:
    """Parks until cancelled, then fails with an error of its own."""
    try:
        await report.asend("running")
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise ValueError("failed while stopping") from None


FUNCTIONS: dict[str, dict[str, Callable[..., Any]]] = {
    "cooperative": {"sync": cooperative, "async": acooperative},
    "returns_stopped": {"sync": returns_stopped, "async": areturns_stopped},
    "ends_on_stop": {"sync": ends_on_stop, "async": aends_on_stop},
    "fails_stopping": {"sync": fails_stopping, "async": afails_stopping},
}


# -- the ways to get a Task ----------------------------------------------------


class Ways:
    """Spawns a function the way under test, on one runtime and, for the
    scheduler's ways, one scheduler made on first use."""

    def __init__(self, rt: Runtime, way: str, flavor: str) -> None:
        self.rt = rt
        self.way = way
        self.flavor = flavor
        self._sched: Scheduler | None = None

    @property
    def sched(self) -> Scheduler:
        if self._sched is None:
            self._sched = Scheduler(self.rt, SchedulerPolicy(max_workers=2))
        return self._sched

    def spawn(self, what: str, *args: Any, done: Chan[Any] | None = None) -> Task:
        fn = FUNCTIONS[what][self.flavor]
        if self.way == "runtime":
            return self.rt.spawn(fn, *args, done=done)
        if self.way == "runtime-process":
            return self.rt.spawn(fn, *args, done=done, process=True)
        if self.way == "scheduler":
            return self.sched.spawn(fn, *args, done=done)
        return self.sched.spawn(fn, *args, done=done, process=True)

    def gated(self, pool: Pool, what: str, *args: Any) -> Task | None:
        """As spawn(), through *pool*, which is in front of what the way
        spawns on (spawner()): None if it has no slot free."""
        fn = FUNCTIONS[what][self.flavor]
        return pool.try_spawn(fn, *args, process=self.way.endswith("-process"))

    def spawner(self) -> Runtime | Scheduler:
        """What the way spawns on: the runtime, or its scheduler."""
        return self.rt if self.way.startswith("runtime") else self.sched


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into processes, which a
    mock cannot be."""
    runtime = Runtime(LoggerFactory.create_root(LogConfig.from_params(level="warning")))
    runtime.start()
    yield runtime
    runtime.stop(timeout=DUE)


@pytest.fixture(params=WAYS, ids=lambda way: "-".join(way))
def ways(request: pytest.FixtureRequest, rt: Runtime) -> Ways:
    way, flavor = request.param
    return Ways(rt, way, flavor)


def next_on(chan: Chan[Any]) -> Any:
    return chan.recv(timeout=DUE)


def hook_fails() -> None:
    """A hook on a task's end that breaks its rule not to raise."""
    raise ValueError("hook failed")


# -- the contract --------------------------------------------------------------


class TestCancel:
    def test_the_task_ends_once_its_function_has(self, ways: Ways) -> None:
        """Its last act, reported on the Chan its end goes to, comes before
        the end: the Task does not end while its function still runs."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report, done=report)
        assert next_on(report) == "running"
        task.cancel()
        assert next_on(report) == "stopping"
        assert isinstance(next_on(report), TaskDone)

    # A cancelled task ends with what its function did: the three cases below

    def test_a_function_returning_after_its_stop_gives_its_result(
        self, ways: Ways
    ) -> None:
        report: Chan[Any] = Chan(None)
        task = ways.spawn("returns_stopped", report)
        assert next_on(report) == "running"
        task.cancel()
        assert task.wait(DUE) == "finished"

    def test_a_function_ended_by_its_stop_ends_the_task_stopped(
        self, ways: Ways
    ) -> None:
        """Ended by the stop's own signal: a wait the stop ended, or the
        cancel at its await."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("ends_on_stop", report)
        assert next_on(report) == "running"
        task.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)

    def test_an_error_raised_while_stopping_is_the_outcome(self, ways: Ways) -> None:
        """A failure while stopping is never lost: the task ends with the
        error its function raised, not as stopped."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("fails_stopping", report)
        assert next_on(report) == "running"
        task.cancel()
        with pytest.raises(ValueError, match="failed while stopping"):
            task.wait(DUE)

    def test_cancel_returns_the_task(self, ways: Ways) -> None:
        """For chaining: cancel it, then wait for its end."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("returns_stopped", report)
        assert next_on(report) == "running"
        assert task.cancel() is task
        assert task.wait(DUE) == "finished"


class TestJoin:
    def test_join_is_true_only_once_the_function_has_ended(self, ways: Ways) -> None:
        """False while the function runs. True only after its last act, which
        is on the Chan by then: nothing is left to wait for."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        assert task.join(0) is False
        task.cancel()
        assert task.join(DUE) is True
        assert report.recv(timeout=0) == "stopping"
        assert not task.alive()

    def test_join_never_raises_the_outcome(self, ways: Ways) -> None:
        """The task failed: join() says it has ended, wait() raises why."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("fails_stopping", report)
        assert next_on(report) == "running"
        task.cancel()
        assert task.join(DUE) is True
        with pytest.raises(ValueError, match="failed while stopping"):
            task.wait(DUE)

    def test_a_task_whose_end_goes_to_a_done_chan_is_joined(self, ways: Ways) -> None:
        """wait() refuses such a task, its outcome being the Chan's; join()
        gives no outcome, and waits for it as for any."""
        report: Chan[Any] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        task = ways.spawn("cooperative", report, done=done)
        assert next_on(report) == "running"
        assert task.cancel().join(DUE) is True
        assert isinstance(next_on(done), TaskDone)

    def test_a_coroutine_joins_a_task(self, ways: Ways) -> None:
        """ajoin(), from a task on the runtime's loop: False at once while
        the function runs, True once it has ended, its outcome not raised."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("fails_stopping", report)
        assert next_on(report) == "running"

        async def joins() -> tuple[bool, bool]:
            running = await task.ajoin(0)
            task.cancel()
            return running, await task.ajoin(DUE)

        assert ways.rt.spawn(joins).wait(DUE) == (False, True)


class TestEndHook:
    """Task._when_ended(), private: the runtime's own hook on a task's end,
    which ``await task`` and a Pool's slot rest on."""

    def test_it_is_called_once_after_the_functions_last_act(self, ways: Ways) -> None:
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        task._when_ended(lambda: report.send("ended", timeout=0))
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"
        # Once: a hook on the ended task runs at once, on this thread, and
        # nothing came between the first call and its message
        assert task.join(DUE) is True
        task._when_ended(lambda: report.send("at once", timeout=0))
        assert report.recv(timeout=0) == "at once"

    def test_an_unregistered_hook_is_not_called(self, ways: Ways) -> None:
        """Hooks are called in the order they were registered: the one
        unregistered would have sent before the one after it."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        forget = task._when_ended(lambda: report.send("forgotten", timeout=0))
        task._when_ended(lambda: report.send("ended", timeout=0))
        forget()
        forget()  # twice is harmless
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"

    def test_a_hook_that_raises_stops_neither_the_next_nor_the_done_send(
        self, ways: Ways
    ) -> None:
        """A hook must not raise; one that does is logged, and the task's
        end still reaches the hooks after it and its done Chan."""
        report: Chan[Any] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        task = ways.spawn("cooperative", report, done=done)
        assert next_on(report) == "running"
        task._when_ended(hook_fails)
        task._when_ended(lambda: report.send("ended", timeout=0))
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"
        assert isinstance(next_on(done), TaskDone)

    def test_the_task_has_not_ended_until_its_hooks_have_run(self, ways: Ways) -> None:
        """While a hook runs, join() answers that the task still runs, and a
        hook registered then comes after it: whoever sees the end sees what
        the hooks did, a Pool's slot given back among it."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        running, release = threading.Event(), threading.Event()
        order: list[str] = []

        def parks() -> None:  # Breaks the rule not to block: holds the end open
            running.set()
            release.wait(DUE)
            order.append("first")

        task._when_ended(parks)
        task.cancel()
        assert running.wait(DUE)
        try:
            assert task.join(0) is False
            task._when_ended(lambda: order.append("second"))
            assert order == []
        finally:
            release.set()
        assert task.join(DUE) is True
        assert order == ["first", "second"]

    def test_it_is_called_for_a_process_that_was_killed(self, rt: Runtime) -> None:
        """No code of the function's runs then: the runtime sees the end."""
        report: Chan[Any] = Chan(None)
        task = rt.spawn(cooperative, report, process=True)
        assert next_on(report) == "running"
        task._when_ended(lambda: report.send("ended", timeout=0))
        process = task.process
        assert process is not None
        process.kill()
        assert next_on(report) == "ended"
        assert task.join(DUE) is True


class TestPool:
    """A Pool in front of each way: its slot is held as long as the function
    runs, whatever runs it."""

    def test_a_slot_comes_back_once_the_function_has_ended(self, ways: Ways) -> None:
        """Held while the function runs, its stop included. Back by the time
        a hook registered after the pool's own is called, which is after the
        function's last act."""
        pool = Pool(ways.spawner(), 1)
        report: Chan[Any] = Chan(None)
        task = ways.gated(pool, "cooperative", report)
        assert task is not None
        assert next_on(report) == "running"
        assert ways.gated(pool, "cooperative", report) is None
        task._when_ended(lambda: report.send("ended", timeout=0))
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"
        again = ways.gated(pool, "cooperative", report)
        assert again is not None
        assert next_on(report) == "running"
        assert again.cancel().join(DUE) is True
