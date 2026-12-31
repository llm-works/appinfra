# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Task.join() with stop=: the wait ends as the stop is set, and the task
waited for runs on."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator

import pytest

from appinfra.runtime import Chan, Runtime, StoppedError, StopSignal, Task, this_task
from appinfra.stop import StopEvent
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

DUE = 30.0


def until_stopped() -> None:
    this_task().stop.wait(DUE)


def joins(other: Task, waiting: Chan[None]) -> str:
    """Join *other* until this task is stopped; how the wait ended."""
    waiting.send(None)
    try:
        other.join(DUE, stop=this_task().stop)
    except StoppedError:
        return "the wait was stopped"
    return "the task ended"


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), local_config()) as runtime:
        yield runtime


@pytest.fixture
def running(rt: Runtime) -> Iterator[Task]:
    task = rt.spawn(until_stopped)
    yield task
    task.cancel()


class TestAStopSet:
    @pytest.mark.parametrize("make", [StopSignal, StopEvent])
    def test_before_the_wait_ends_it_at_once(
        self, running: Task, make: Callable[[], StopSignal | StopEvent]
    ) -> None:
        stop = make()
        stop.set()
        with pytest.raises(StoppedError):
            running.join(DUE, stop=stop)
        assert running.alive()

    def test_while_waiting_ends_the_wait(self, rt: Runtime, running: Task) -> None:
        waiting: Chan[None] = Chan(1)
        waiter = rt.spawn(joins, running, waiting)
        waiting.recv(DUE)
        waiter.cancel()
        assert waiter.wait(DUE) == "the wait was stopped"
        assert running.alive()

    def test_is_nothing_to_a_task_that_has_ended(self, rt: Runtime) -> None:
        stop = StopSignal()
        stop.set()
        task = rt.spawn(lambda: 7)
        assert task.join(DUE)
        assert task.join(DUE, stop=stop)


class TestAStopNotSet:
    def test_the_wait_ends_with_the_task(self, rt: Runtime, running: Task) -> None:
        waiting: Chan[None] = Chan(1)
        waiter = rt.spawn(joins, running, waiting)
        waiting.recv(DUE)
        running.cancel()
        assert waiter.wait(DUE) == "the task ended"

    def test_the_wait_ends_at_its_timeout(self, running: Task) -> None:
        assert running.join(0, stop=StopSignal()) is False


def raised_by(call: Callable[[], object]) -> BaseException | None:
    """What *call*() raised, from a thread of its own; None if it returned.
    Bounded: a call that blocks fails the test, not hangs it."""
    came: list[BaseException | None] = []

    def run() -> None:
        try:
            call()
            came.append(None)
        except BaseException as e:
            came.append(e)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(DUE)
    assert came, "the call blocked: a negative timeout was taken for none"
    return came[0]


@pytest.mark.parametrize("timeout", [-1, -0.5])
@pytest.mark.parametrize("wait", ["join", "wait", "ajoin"])
def test_a_negative_timeout_is_refused(
    running: Task, wait: str, timeout: float
) -> None:
    """As a channel wait refuses one: at once, whatever the value."""

    def waits() -> None:
        came = getattr(running, wait)(timeout)
        if wait == "ajoin":
            asyncio.run(came)

    error = raised_by(waits)
    assert isinstance(error, ValueError), error
    assert "0 or more" in str(error)
    assert running.alive()
