# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Task.join() with stop=: the wait ends as the stop is set, and the task
waited for runs on."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.runtime import Chan, Runtime, StoppedError, StopSignal, Task, this_task
from tests.helpers.lg import quiet_lg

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
    with Runtime(quiet_lg()) as runtime:
        yield runtime


@pytest.fixture
def running(rt: Runtime) -> Iterator[Task]:
    task = rt.spawn(until_stopped)
    yield task
    task.cancel()


class TestAStopSet:
    def test_before_the_wait_ends_it_at_once(self, running: Task) -> None:
        stop = StopSignal()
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
