# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Task contract: one set of assertions over every way to get a Task, on
the runtime or through a Scheduler, in a process of its own or not, for a
plain function and an async one. Each way gives the same observable result."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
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
