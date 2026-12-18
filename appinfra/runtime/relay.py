# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Where the records a process task's child logs are handled in the parent:
on an I/O thread of the runtime's own (chan/io.py), never on rt-io, which a
handler would hold. Each child writes its records to a log socket of its own,
which that thread reads as a connection: a slow handler stops the reads, the
socket fills, and the child's log calls wait. The child's rt-io, which must
not wait, posts its records to the system Chan instead. Internal."""

from __future__ import annotations

import functools
import pickle
import socket
import threading
from collections.abc import Callable
from typing import Protocol

from ..log import Logger
from ..log.mp.carry import handle_record
from .chan import Chan
from .chan.errors import ClosedError
from .chan.io import IO, Conn
from .chan.waiter import Outcome, Waiter

THREAD_NAME = "appinfra-rt-log"


class Relay(Protocol):
    """Hands the records the children send to the runtime logger's handlers."""

    @property
    def system(self) -> Chan[bytes]:
        """The Chan a child's rt-io posts its pickled records to."""

    def watch(self, sock: socket.socket, on_end: Callable[[], None]) -> None:
        """Handle the records on *sock*, a child's log socket, until it ends
        or the relay closes; then call *on_end*, which must not raise, on the
        relay's thread. Closed unread once the relay is."""

    def close(self, timeout: float) -> None:
        """Stop, dropping the records not yet read; wait *timeout* seconds at most."""


class ThreadRelay:
    """Reads the log sockets and the system Chan on an I/O thread of its own,
    started by the first watch()."""

    def __init__(self, lg: Logger) -> None:
        """A relay to *lg*'s handlers, its thread not started."""
        self._lg = lg
        self._system: Chan[bytes] = Chan(None)
        self._lock = threading.Lock()  # guards _io and _closed
        self._io: IO | None = None
        self._closed = False

    @property
    def system(self) -> Chan[bytes]:
        """The Chan a child's rt-io posts its pickled records to."""
        return self._system

    def watch(self, sock: socket.socket, on_end: Callable[[], None]) -> None:
        """Serve *sock* on the thread, starting it with the first."""
        with self._lock:
            io = None if self._closed else self._io or self._start()
        if io is None:
            sock.close()
            return
        try:
            io.open(sock, self._on_frame, lambda _: on_end())
        except ClosedError:  # closed since: never read
            sock.close()

    def close(self, timeout: float) -> None:
        """Close the system Chan and stop the thread; no more is watched."""
        with self._lock:
            self._closed = True
            io = self._io
        self._system.close()
        if io is not None:
            io.stop(timeout)

    def _start(self) -> IO:
        """Start the thread, which takes what the system Chan receives; under
        the lock."""
        io = self._io = IO(self._lg, name=THREAD_NAME)
        io.start()
        self._system._feed(_Posted(self._lg, io))
        return io

    def _on_frame(self, conn: Conn, payload: bytes) -> None:
        """Thread: a record from a log socket."""
        _handle(self._lg, payload)


class _Posted(Waiter):
    """The relay's receiver on its system Chan: each value is handled on the
    relay's thread. Settled under the Chan's lock."""

    __slots__ = ("_lg", "_io")

    stays = True

    def __init__(self, lg: Logger, io: IO) -> None:
        """The receiver handing values to *lg*'s handlers on *io*'s thread."""
        super().__init__()
        self._lg = lg
        self._io = io

    def settle(self, outcome: Outcome) -> None:
        """Pass a value on and stay pending, for the next one; or end."""
        if outcome is Outcome.DONE:
            self._io.call_soon(functools.partial(_handle, self._lg, self.value))
            return
        self.outcome = outcome

    def wake(self) -> None:
        """Nothing waits on it."""


def _handle(lg: Logger, payload: bytes) -> None:
    """Hand the record *payload* pickles to *lg*'s handlers."""
    try:
        record = pickle.loads(payload)
    except Exception as e:
        lg.warning(
            "child log record dropped: cannot be decoded", extra={"exception": e}
        )
        return
    handle_record(lg, record)
