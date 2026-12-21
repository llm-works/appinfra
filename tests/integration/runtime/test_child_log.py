# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process task's child logging through its log socket: a slow handler holds
the child's log calls, loses nothing, and leaves the child's rt-io free."""

from __future__ import annotations

import logging
import select
import threading
import time
from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    ProcessConfig,
    Runtime,
    StoppedError,
    Target,
    this_task,
)
from appinfra.runtime.core.cross import child_io
from appinfra.runtime.core.cross import controls as controls_module
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 30.0

# A log socket far smaller than the records a test logs
LOG_BUFFER = 4096


class Held(logging.Handler):
    """Keeps the messages it handles; holds the first until *go*. *arrived*
    is set once a message starting *awaited* is handled."""

    def __init__(self, awaited: str = "") -> None:
        super().__init__()
        self.handled: list[str] = []
        self.entered = threading.Event()
        self.go = threading.Event()
        self.awaited = awaited
        self.arrived = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if not self.handled:
            self.entered.set()
            self.go.wait(DUE)
        self.handled.append(message)
        if self.awaited and message.startswith(self.awaited):
            self.arrived.set()


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    """A runtime whose children have a small log socket."""
    runtime = Runtime(lg, local_config(process=ProcessConfig(log_buffer=LOG_BUFFER)))
    runtime.start()
    yield runtime
    runtime.cancel().join()


# The children run these by name: module level, as they find them by name


def logs_until_full(count: int, ask: Chan[str], out: Chan[tuple[int, bool]]) -> None:
    """Log *count* records of about 1 KB on a thread. Once the log socket is
    full, and the parent asks, send *out* how many were logged and whether
    the thread still logs; or, if it ended first, that count and False."""
    lg = this_task().lg
    logged = 0

    def writes() -> None:
        nonlocal logged
        for i in range(count):
            lg.warning("r%d %s", i, "x" * 1000)
            logged = i + 1

    writer = threading.Thread(target=writes)
    writer.start()
    _until_full(writer)
    ask.recv(timeout=DUE)
    out.send((logged, writer.is_alive()), timeout=DUE)
    writer.join()


def _until_full(writer: threading.Thread) -> None:
    """Wait until the log socket has no room left, or *writer* has ended.
    Polled: nothing signals it."""
    sink = controls_module._Child.sink  # Private: the child's log sink
    assert sink is not None and sink._sock is not None  # Private: its socket
    deadline = time.monotonic() + DUE
    while select.select([], [sink._sock], [], 0)[1] and writer.is_alive():
        assert time.monotonic() < deadline, "the log socket never filled"
        time.sleep(0.001)


def logs_then_waits(count: int, out: Chan[str]) -> None:
    """Log *count* records, say so, and wait to be killed."""
    lg = this_task().lg
    for i in range(count):
        lg.warning("r%d", i)
    out.send("logged", timeout=DUE)
    threading.Event().wait()


def blocks_a_write_then_logs_on_rt_io(out: Chan[str]) -> None:
    """Log one record the parent holds; then, on a thread, one larger than
    any log socket, whose write waits for the parent. Meanwhile log on rt-io,
    then send *out* two values: the second goes once the first send has
    returned, its Result read by rt-io, which a stuck rt-io never reads."""
    lg = this_task().lg
    lg.warning("first")
    writer = threading.Thread(target=lambda: lg.warning("big %s", "x" * (1 << 20)))
    writer.start()
    _until_writing()
    child_io().call_soon(lambda: lg.warning("on rt-io"))
    out.send("sent", timeout=DUE)
    out.send("rt-io free", timeout=DUE)
    writer.join()


def _until_writing() -> None:
    """Wait until a thread holds the sink's lock, as it does while it writes.
    Polled: nothing signals it."""
    sink = controls_module._Child.sink  # Private: the child's log sink
    assert sink is not None
    deadline = time.monotonic() + DUE
    while not sink._lock.locked():  # Private: held by the writing thread
        assert time.monotonic() < deadline, "the writer never began its write"
        time.sleep(0.001)


def test_records_beyond_the_log_socket_wait_and_all_arrive(
    rt: Runtime, lg: Logger
) -> None:
    """The handler holds the first record while the child logs about 1 MB,
    several times what the parent takes in meanwhile: the child's log calls
    wait, far short of the end; once released, every record arrives, in
    order, by the task's end."""
    held = Held()
    lg.addHandler(held)
    ask: Chan[str] = Chan(1)
    out: Chan[tuple[int, bool]] = Chan(1)
    task = rt.spawn(logs_until_full, 1000, ask, out, target=Target.ISOLATED)
    assert held.entered.wait(DUE)
    ask.send("how far", timeout=DUE)
    logged, logging = out.recv(timeout=DUE)
    assert logging and logged < 1000
    held.go.set()
    task.wait(DUE)
    assert held.handled == [f"r{i} {'x' * 1000}" for i in range(1000)]


def test_a_killed_childs_records_are_handled_by_its_end(
    rt: Runtime, lg: Logger
) -> None:
    """What the child wrote before SIGKILL is in its log socket: handled
    before the task ends."""
    held = Held()
    held.go.set()
    lg.addHandler(held)
    out: Chan[str] = Chan(1)
    task = rt.spawn(logs_then_waits, 20, out, target=Target.ISOLATED)
    assert out.recv(timeout=DUE) == "logged"
    assert task.kill().join(DUE)
    with pytest.raises(StoppedError):
        task.wait(0)
    assert held.handled == [f"r{i}" for i in range(20)]


def test_rt_io_logs_and_runs_while_a_write_waits(rt: Runtime, lg: Logger) -> None:
    """A thread of the child waits in a write the held handler blocks: the
    child's rt-io still logs, without waiting, and carries a Chan's send."""
    held = Held(awaited="on rt-io")
    lg.addHandler(held)
    out: Chan[str] = Chan(1)
    task = rt.spawn(blocks_a_write_then_logs_on_rt_io, out, target=Target.ISOLATED)
    assert held.entered.wait(DUE)
    assert out.recv(timeout=DUE) == "sent"
    assert out.recv(timeout=DUE) == "rt-io free"
    held.go.set()
    task.wait(DUE)
    assert held.arrived.wait(DUE)  # posted: it may come after the task's end
    assert held.handled[0] == "first"
    assert any(m.startswith("big ") for m in held.handled)
