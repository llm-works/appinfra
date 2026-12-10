# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's I/O thread delivers what ends the waits of its process: a
wait made on it, as from a process task's end hook, is refused at once."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import Chan, Runtime, Target, TaskDone, this_task
from tests.helpers.lg import quiet_lg

DUE = 30.0
REFUSED = "on the runtime's I/O thread"


def pid() -> int:
    return os.getpid()


def until_stopped() -> None:
    this_task().stop.wait(DUE)


def once_let_go(gate: Chan[None]) -> int:
    gate.recv(DUE)
    return os.getpid()


def spawns_at_an_end() -> str:
    """In a child: spawn from a remote task's end callback, which runs on the
    child's I/O thread; what came of it."""
    me = this_task()
    came: list[str] = []
    called = threading.Event()

    def at_end(_: TaskDone) -> None:
        try:
            me.spawn(pid, target=Target.LOCAL)
            came.append("spawned")
        except Exception as e:
            came.append(f"{type(e).__name__}: {e}")
        finally:
            called.set()

    first = me.spawn(until_stopped, target=Target.ISOLATED)
    first._on_end(at_end)
    first.cancel()
    return came[0] if called.wait(DUE) else "the callback never returned"


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg()) as runtime:
        yield runtime


def at_the_end_of_a_process_task(rt: Runtime, waits: Callable[[], Any]) -> Any:
    """What *waits*() gave, or raised, called from the end callback of a
    process task: on the I/O thread."""
    gate: Chan[None] = Chan(1)
    came: list[Any] = []
    called = threading.Event()

    def at_end(_: TaskDone) -> None:
        try:
            came.append(waits())
        except BaseException as e:
            came.append(e)
        finally:
            called.set()

    task = rt.spawn(once_let_go, gate, target=Target.ISOLATED)
    task._on_end(at_end)
    gate.send(None)
    assert called.wait(DUE), "the callback never returned: the I/O thread waits"
    assert task.wait(DUE) != os.getpid()  # the I/O thread serves on
    return came[0]


class TestAWaitInAnEndCallback:
    def test_for_a_task_is_refused(self, rt: Runtime) -> None:
        other = rt.spawn(until_stopped)
        came = at_the_end_of_a_process_task(rt, other.wait)
        assert isinstance(came, RuntimeError) and REFUSED in str(came), came
        other.cancel()

    def test_for_a_task_that_has_ended_is_none(self, rt: Runtime) -> None:
        other = rt.spawn(pid)
        other.join(DUE)
        assert at_the_end_of_a_process_task(rt, other.wait) == os.getpid()

    def test_on_a_channel_is_refused(self, rt: Runtime) -> None:
        empty: Chan[int] = Chan(1)
        came = at_the_end_of_a_process_task(rt, empty.recv)
        assert isinstance(came, RuntimeError) and REFUSED in str(came), came

    def test_on_a_channel_with_a_value_is_none(self, rt: Runtime) -> None:
        full: Chan[int] = Chan(1)
        full.send(7)
        assert at_the_end_of_a_process_task(rt, full.recv) == 7

    def test_a_shutdown_is_refused(self, rt: Runtime) -> None:
        came = at_the_end_of_a_process_task(rt, rt.shutdown)
        assert isinstance(came, RuntimeError) and REFUSED in str(came), came


def test_a_spawn_from_an_end_callback_in_a_child_is_refused(rt: Runtime) -> None:
    """Each time, where it would hang only once an id range is used up."""
    child = rt.spawn(spawns_at_an_end, target=Target.ISOLATED)
    try:
        assert child.join(DUE), "the child never ended: its I/O thread waits"
        came = child.wait(0)
        assert came.startswith("RuntimeError") and REFUSED in came, came
    finally:
        child.kill()
