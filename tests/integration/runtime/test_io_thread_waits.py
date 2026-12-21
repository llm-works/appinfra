# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's I/O thread delivers what ends the waits of its process: a
wait made on it, as from a process task's end hook, is refused at once."""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import Chan, Runtime, Target, TaskDone, this_task
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

DUE = 30.0
REFUSED = "on appinfra-rt-io, a runtime thread that must not wait"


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


class WaitsAsItIsRestored:
    """A value whose restore waits on a channel: on the I/O thread of the
    process that receives it."""

    def __getstate__(self) -> dict[str, Any]:
        return {}

    def __setstate__(self, state: dict[str, Any]) -> None:
        Chan[int](1).recv()


# In a child: what a SendsAsItIsRestored's send raised, once restored there
_SEEN: list[str] = []


class SendsAsItIsRestored:
    """A value whose restore sends on *out*, a Chan of the main process: in
    the child that receives it, a proxy's call made on the child's I/O
    thread."""

    def __init__(self, out: Chan[str]) -> None:
        self.out = out

    def __getstate__(self) -> dict[str, Any]:
        return {"out": self.out}

    def __setstate__(self, state: dict[str, Any]) -> None:
        try:
            state["out"].send("sent from a restore")
            _SEEN.append("sent")
        except Exception as e:
            _SEEN.append(f"{type(e).__name__}: {e}")


class ReceivesAsItIsRestored:
    """A value whose restore receives from a Chan that already holds one:
    a call that may wait, though this one would not."""

    def __getstate__(self) -> dict[str, Any]:
        return {}

    def __setstate__(self, state: dict[str, Any]) -> None:
        ready: Chan[int] = Chan(1)
        ready.send(7, timeout=0)  # a timeout of 0 waits for nothing: allowed
        try:
            _SEEN.append(f"received {ready.recv()}")
        except Exception as e:
            _SEEN.append(f"{type(e).__name__}: {e}")


def receives_what_sends(inbox: Chan[Any]) -> str:
    """In a child: receive a SendsAsItIsRestored; what its restore's send did."""
    with contextlib.suppress(Exception):  # its restore may fail the receive
        inbox.recv(DUE)
    return _SEEN[0] if _SEEN else "never restored"


def sends_what_waits(out: Chan[Any]) -> str:
    """In a child: send a value whose restore waits; how the send ended."""
    try:
        out.send(WaitsAsItIsRestored(), DUE)
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return "sent"


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(quiet_lg(), local_config()) as runtime:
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

    def test_on_a_channel_with_a_value_is_refused_all_the_same(
        self, rt: Runtime
    ) -> None:
        full: Chan[int] = Chan(1)
        full.send(7)
        came = at_the_end_of_a_process_task(rt, full.recv)
        assert isinstance(came, RuntimeError) and REFUSED in str(came), came

    def test_with_a_timeout_of_0_is_none(self, rt: Runtime) -> None:
        full: Chan[int] = Chan(1)
        full.send(7)
        assert at_the_end_of_a_process_task(rt, lambda: full.recv(timeout=0)) == 7

    def test_the_runtimes_join_is_refused(self, rt: Runtime) -> None:
        came = at_the_end_of_a_process_task(rt, rt.join)
        assert isinstance(came, RuntimeError) and REFUSED in str(came), came


def test_a_value_whose_restore_waits_fails_its_send(rt: Runtime) -> None:
    """The restore runs on the I/O thread here: its wait raises, and the
    sender in the other process gets the error."""
    out: Chan[Any] = Chan(1)
    came = rt.spawn(sends_what_waits, out, target=Target.ISOLATED).wait(DUE)
    assert came.startswith("RuntimeError") and REFUSED in came, came
    for place in ("log handler", "__setstate__"):
        assert place in came, "the error names where caller code runs there"
    assert rt.spawn(pid, target=Target.ISOLATED).wait(DUE) != os.getpid()


def test_a_send_to_another_process_on_the_io_thread_sends_nothing(
    rt: Runtime,
) -> None:
    """Refused before the call leaves the process: the channel it was to
    reach stays empty."""
    out: Chan[str] = Chan(1)
    inbox: Chan[Any] = Chan(1)
    inbox.send(SendsAsItIsRestored(out))
    came = rt.spawn(receives_what_sends, inbox, target=Target.ISOLATED).wait(DUE)
    assert came.startswith("RuntimeError") and REFUSED in came, came
    with pytest.raises(TimeoutError):
        out.recv(timeout=0)


def test_a_call_that_may_wait_is_refused_though_it_would_not(rt: Runtime) -> None:
    """As on an event loop: a channel's call is refused for what it may do,
    not for what it happens to do, so the outcome does not depend on timing."""
    inbox: Chan[Any] = Chan(1)
    inbox.send(ReceivesAsItIsRestored())
    came = rt.spawn(receives_what_sends, inbox, target=Target.ISOLATED).wait(DUE)
    assert came.startswith("RuntimeError") and REFUSED in came, came


def test_a_spawn_on_a_childs_io_thread_waits_for_nothing(rt: Runtime) -> None:
    """Its id is the child's own to give: nothing is asked of the parent."""
    child = rt.spawn(spawns_at_an_end, target=Target.ISOLATED)
    try:
        assert child.join(DUE), "the child never ended: its I/O thread waits"
        assert child.wait(0) == "spawned"
    finally:
        child.kill()
