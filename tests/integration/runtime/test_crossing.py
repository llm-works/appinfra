# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Crossing.watch_log(): a run's log ends after the child's records, however
long their handling takes."""

from __future__ import annotations

import logging
import pickle
import socket
import threading

from appinfra.runtime.chan.io import framed
from appinfra.runtime.core.cross import Crossing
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


def test_the_log_socket_buffers_what_was_asked() -> None:
    """Both ends hold at least the bytes asked: the OS may round up (Linux
    doubles them), and caps only far above this size."""
    lg = quiet_lg()
    relay = ThreadRelay(lg)
    with running_io() as io:
        crossing = Crossing(lg, io, relay, NO_CONTROLS, LOG_BUFFER)
        child_end = crossing.linked.log
        assert child_end.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) >= LOG_BUFFER
        here = crossing._log  # Private: the relay's end, not yet watched
        assert here is not None
        assert here.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF) >= LOG_BUFFER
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
