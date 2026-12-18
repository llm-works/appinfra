# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Crossing.watch_log(): a run's log ends after the child's records, however
long their handling takes; and the child's sink, which writes them."""

from __future__ import annotations

import errno
import logging
import pickle
import socket
import threading
import time
from typing import Any

import pytest

from appinfra.runtime import Chan
from appinfra.runtime.chan.io import framed
from appinfra.runtime.core.cross import Crossing
from appinfra.runtime.core.cross import controls as controls_module
from appinfra.runtime.relay import ThreadRelay
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import NO_CONTROLS, running_io

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0

# The log socket's buffer, in bytes: small, as a test may ask any size
LOG_BUFFER = 16 << 10


class SlowFirst(logging.Handler):
    """Keeps the messages it handles; holds the first until *go* (not
    *release*: a Handler's release() frees its lock)."""

    def __init__(self) -> None:
        super().__init__()
        self.handled: list[str] = []
        self.entered = threading.Event()
        self.go = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if not self.handled:
            self.entered.set()
            self.go.wait(DUE)
        self.handled.append(record.getMessage())


def test_the_log_ends_after_the_records_however_long_they_take() -> None:
    """The relay is held on the first record as the child's end of the log
    socket closes: the end comes once all three are handled."""
    lg = quiet_lg()
    slow = SlowFirst()
    lg.addHandler(slow)
    relay = ThreadRelay(lg)
    seen: list[list[str]] = []
    done = threading.Event()
    try:
        with running_io() as io:
            crossing = Crossing(lg, io, relay, NO_CONTROLS, LOG_BUFFER)
            for i in range(3):  # as the child writes its records
                record = logging.LogRecord(
                    "t", logging.WARNING, "t.py", i, f"r{i}", (), None
                )
                crossing.linked.log.sendall(framed(pickle.dumps(record)))
            crossing.handed()  # the child's end closed here: its log ends
            crossing.watch_log(lambda: (seen.append(list(slow.handled)), done.set()))
            assert slow.entered.wait(DUE)
            crossing.close()
        assert not done.is_set()  # held behind the records, rt-io stopped or not
        slow.go.set()
        assert done.wait(DUE)
        assert seen == [["r0", "r1", "r2"]]
    finally:
        slow.go.set()
        relay.close(DUE)


def test_the_childs_end_buffers_what_was_asked() -> None:
    """The child's end holds the bytes asked: at most twice them, as Linux
    doubles what is asked; the OS caps only far above this size."""
    lg = quiet_lg()
    relay = ThreadRelay(lg)
    with running_io() as io:
        crossing = Crossing(lg, io, relay, NO_CONTROLS, LOG_BUFFER)
        child_end = crossing.linked.log
        size = child_end.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        assert LOG_BUFFER <= size <= 2 * LOG_BUFFER
        crossing.close()
    relay.close(DUE)


def test_the_relay_reads_the_log_socket_with_the_buffer_asked() -> None:
    """Watched, the relay's end keeps the buffer asked for, not the link's:
    at most twice it, as Linux doubles what is asked."""
    lg = quiet_lg()
    relay = ThreadRelay(lg)
    with running_io() as io:
        crossing = Crossing(lg, io, relay, NO_CONTROLS, LOG_BUFFER)
        here = crossing._log  # Private: the relay's end, until watched
        assert here is not None
        crossing.handed()
        crossing.watch_log(lambda: None)
        size = here.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        assert LOG_BUFFER <= size <= 2 * LOG_BUFFER
        crossing.close()
    relay.close(DUE)


def test_a_buffer_the_os_refuses_keeps_its_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OS that refuses the size asked, as macOS does past its maximum:
    the crossing opens all the same, its log socket at the kernel's default."""
    setsockopt = socket.socket.setsockopt

    def refuses(sock: socket.socket, level: int, option: int, value: Any) -> None:
        if option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            raise OSError(errno.ENOBUFS, "No buffer space available")
        setsockopt(sock, level, option, value)

    monkeypatch.setattr(socket.socket, "setsockopt", refuses)
    lg = quiet_lg()
    relay = ThreadRelay(lg)
    with running_io() as io:
        crossing = Crossing(lg, io, relay, NO_CONTROLS, LOG_BUFFER)
        crossing.close()
    relay.close(DUE)


def test_a_crossing_closed_unwatched_closes_its_log_socket() -> None:
    """A child that never started: both ends of the log socket go."""
    lg = quiet_lg()
    relay = ThreadRelay(lg)
    with running_io() as io:
        crossing = Crossing(lg, io, relay, NO_CONTROLS, LOG_BUFFER)
        child_end = crossing.linked.log
        crossing.close()
        assert child_end.fileno() == -1
        assert crossing._log is None  # Private: this end, closed and dropped
    relay.close(DUE)


def record(message: str) -> logging.LogRecord:
    """A record of *message*."""
    return logging.LogRecord("t", logging.WARNING, "t.py", 1, message, (), None)


def test_a_record_rt_io_logs_as_the_sink_opens_is_posted_not_held() -> None:
    """The sink writes a held record the parent never reads: one logged on
    rt-io meanwhile goes to the system Chan, without waiting for that write."""
    sink = controls_module._Sink()  # Private: the child's sink, made directly
    sink.put(record("x" * (1 << 20)))  # held: no link yet; far beyond the buffer
    here, child_end = socket.socketpair()
    child_end.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, LOG_BUFFER)
    system: Chan[bytes] = Chan(None)
    posted = threading.Event()
    with running_io() as io, here:
        opener = threading.Thread(target=sink.opened, args=(child_end, system, io))
        opener.start()
        _until_writing(sink)
        io.call_soon(lambda: (sink.put(record("on rt-io")), posted.set()))
        assert posted.wait(DUE)
        assert pickle.loads(system.recv(timeout=0)).getMessage() == "on rt-io"
    opener.join(DUE)  # the parent's end closed: the write fails, and ends
    assert not opener.is_alive()


def _until_writing(sink: controls_module._Sink) -> None:
    """Wait until a thread holds *sink*'s lock, as it does while it writes.
    Polled: nothing signals it."""
    deadline = time.monotonic() + DUE
    while not sink._lock.locked():  # Private: held by the writing thread
        assert time.monotonic() < deadline, "the write never began"
        time.sleep(0.001)
