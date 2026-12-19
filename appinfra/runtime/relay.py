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
from .chan.chan import follow
from .chan.errors import ClosedError
from .chan.io import IO, Conn

THREAD_NAME = "appinfra-rt-log"


class Relay(Protocol):
    """Hands the records the children send to the runtime logger's handlers."""

    @property
    def system(self) -> Chan[bytes]:
        """The Chan a child's rt-io posts its pickled records to."""

    def watch(
        self, sock: socket.socket, buffer: int, on_end: Callable[[], None]
    ) -> None:
        """Handle the records on *sock*, a child's log socket buffering
        *buffer* bytes, until it ends or the relay closes; then call *on_end*,
        which must not raise, on the relay's thread. A socket watched once the
        relay is closed is closed unread, and *on_end* is not called; once its
        thread has died, the same, and ClosedError is raised."""

    def close(self, timeout: float) -> bool:
        """Stop, dropping the records not yet read; wait *timeout* seconds at
        most. False if it still runs then."""


class ThreadRelay:
    """Reads the log sockets and the system Chan on an I/O thread of its own,
    started by the first watch()."""

    def __init__(self, lg: Logger, on_died: Callable[[BaseException], None]) -> None:
        """A relay to *lg*'s handlers, its thread not started. *on_died* is
        called, on the thread, with what ended it, if it dies: ends unasked."""
        self._lg = lg
        self._on_died = on_died
        self._system: Chan[bytes] = Chan(None)
        self._lock = threading.Lock()  # guards _io and _closed
        self._io: IO | None = None
        self._closed = False

    @property
    def system(self) -> Chan[bytes]:
        """The Chan a child's rt-io posts its pickled records to."""
        return self._system

    def watch(
        self, sock: socket.socket, buffer: int, on_end: Callable[[], None]
    ) -> None:
        """Serve *sock* on the thread, starting it with the first; *sock* is
        closed if the thread cannot start."""
        try:
            with self._lock:
                io = None if self._closed else self._io or self._start()
        except BaseException:
            sock.close()
            raise
        if io is None:
            sock.close()
            return
        try:
            io.open(sock, self._on_frame, lambda _: on_end(), buffer=buffer)
        except ClosedError:  # closed since, or died: never read
            sock.close()
            if io.died is not None:
                raise ClosedError(f"{THREAD_NAME} died") from io.died

    def close(self, timeout: float) -> bool:
        """Close the system Chan and stop the thread; no more is watched.
        False if the thread still runs *timeout* seconds on."""
        with self._lock:
            self._closed = True
            io = self._io
        self._system.close()
        return io is None or io.stop(timeout)

    def _start(self) -> IO:
        """Start the thread, which takes what the system Chan receives; under
        the lock."""
        io = IO(self._lg, name=THREAD_NAME)
        io.start()
        self._io = io  # once started: a failed start leaves none to stop
        if not io.at_end(functools.partial(self._ended, io)):
            self._ended(io)  # ended already
        lg = self._lg
        follow(self._system, lambda v: io.call_soon(functools.partial(_handle, lg, v)))
        return io

    def _ended(self, io: IO) -> None:
        """Thread, as it ends: report what ended it, if it died."""
        if io.died is not None:
            self._on_died(io.died)

    def _on_frame(self, conn: Conn, payload: bytes) -> None:
        """Thread: a record from a log socket."""
        _handle(self._lg, payload)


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
