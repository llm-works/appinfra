# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The relay: the records the children write to their log sockets, and those
posted to its system Chan, handled on a thread of the runtime's own
(ThreadRelay)."""

from __future__ import annotations

import logging
import pickle
import socket
import struct
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime.chan.io import framed
from appinfra.runtime.relay import ThreadRelay
from tests.helpers.lg import quiet_lg

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


def payload(message: str) -> bytes:
    """A record of *message*, pickled as a child sends it."""
    record = logging.LogRecord("t", logging.WARNING, "t.py", 1, message, (), None)
    return pickle.dumps(record)


class Keeps(logging.Handler):
    """Keeps the messages it handles; holds the first until *go* is set, if
    *held* (not *release*: a Handler's release() frees its lock)."""

    def __init__(self, held: bool = False) -> None:
        super().__init__()
        self.handled: list[str] = []
        self.entered = threading.Event()
        self.go = threading.Event()
        if not held:
            self.go.set()

    def emit(self, record: logging.LogRecord) -> None:
        self.entered.set()
        if not self.handled:
            self.go.wait(DUE)
        self.handled.append(record.getMessage())


@pytest.fixture
def keeps() -> Keeps:
    return Keeps()


@pytest.fixture
def relay(keeps: Keeps) -> Iterator[ThreadRelay]:
    """A relay to a logger whose handler keeps what it handles."""
    lg = quiet_lg()
    lg.addHandler(keeps)
    relay = ThreadRelay(lg)
    yield relay
    keeps.go.set()
    relay.close(DUE)


class Ended:
    """An on_end that records what was handled as it was called, and where."""

    def __init__(self, keeps: Keeps) -> None:
        self._keeps = keeps
        self.seen: list[str] | None = None
        self.thread: str | None = None
        self.done = threading.Event()

    def __call__(self) -> None:
        self.seen = list(self._keeps.handled)
        self.thread = threading.current_thread().name
        self.done.set()


class TestWatch:
    def test_the_records_then_the_end_on_the_relays_thread(
        self, relay: ThreadRelay, keeps: Keeps
    ) -> None:
        here, child = socket.socketpair()
        ended = Ended(keeps)
        relay.watch(here, ended)
        with child:
            for i in range(3):
                child.sendall(framed(payload(f"r{i}")))
        assert ended.done.wait(DUE)
        assert ended.seen == ["r0", "r1", "r2"]
        assert ended.thread == "appinfra-rt-log"

    def test_a_held_handler_holds_the_end(self) -> None:
        """The handler holds the first record as the child's end closes: the
        end comes once all three are handled."""
        keeps = Keeps(held=True)
        lg = quiet_lg()
        lg.addHandler(keeps)
        relay = ThreadRelay(lg)
        here, child = socket.socketpair()
        ended = Ended(keeps)
        try:
            relay.watch(here, ended)
            with child:
                for i in range(3):
                    child.sendall(framed(payload(f"r{i}")))
            assert keeps.entered.wait(DUE)
            assert not ended.done.is_set()
            keeps.go.set()
            assert ended.done.wait(DUE)
            assert ended.seen == ["r0", "r1", "r2"]
        finally:
            keeps.go.set()
            relay.close(DUE)

    def test_a_held_handler_fills_the_socket(self) -> None:
        """While the handler holds a record, the relay reads no further: the
        child's socket fills, and a write that does not wait is refused."""
        keeps = Keeps(held=True)
        lg = quiet_lg()
        lg.addHandler(keeps)
        relay = ThreadRelay(lg)
        here, child = socket.socketpair()
        ended = Ended(keeps)
        try:
            relay.watch(here, ended)
            child.sendall(framed(payload("first")))
            assert keeps.entered.wait(DUE)
            child.setblocking(False)
            written = _fill(child, framed(payload("x" * 1000)))
            child.setblocking(True)
            child.close()
            keeps.go.set()
            assert ended.done.wait(DUE)
            assert len(keeps.handled) == 1 + written
        finally:
            keeps.go.set()
            relay.close(DUE)

    def test_a_frame_longer_than_any_record_ends_the_socket(
        self, relay: ThreadRelay, keeps: Keeps
    ) -> None:
        here, child = socket.socketpair()
        ended = Ended(keeps)
        relay.watch(here, ended)
        with child:
            child.sendall(framed(payload("r0")))
            child.sendall(struct.pack("!I", 0xFFFFFFFF))
            assert ended.done.wait(DUE)
            assert ended.seen == ["r0", "io frame too long"]
            # The relay's end is closed: the child's next write finds it gone
            with pytest.raises(OSError):
                for _ in range(1000):
                    child.sendall(framed(payload("late")))

    def test_a_record_that_does_not_unpickle_is_dropped_and_logged(
        self, relay: ThreadRelay, keeps: Keeps
    ) -> None:
        here, child = socket.socketpair()
        ended = Ended(keeps)
        relay.watch(here, ended)
        with child:
            child.sendall(framed(b"not a pickle"))
            child.sendall(framed(payload("r1")))
        assert ended.done.wait(DUE)
        assert ended.seen == ["child log record dropped: cannot be decoded", "r1"]


def _fill(sock: socket.socket, frame: bytes) -> int:
    """Write *frame* to the non-blocking *sock* until it is full; the number
    written whole. One written in part is finished, waiting."""
    count = 0
    while True:
        try:
            sent = sock.send(frame)
        except BlockingIOError:
            return count
        count += 1
        if sent < len(frame):
            sock.setblocking(True)
            sock.sendall(frame[sent:])
            return count


class TestSystemChan:
    def test_a_posted_record_is_handled(self, relay: ThreadRelay, keeps: Keeps) -> None:
        here, child = socket.socketpair()
        ended = Ended(keeps)
        relay.watch(here, ended)  # the thread starts with the first watch
        relay.system.post(payload("posted"))
        child.close()
        assert ended.done.wait(DUE)
        relay.close(DUE)
        assert keeps.handled == ["posted"]

    def test_close_closes_it(self, relay: ThreadRelay) -> None:
        relay.close(DUE)
        with pytest.raises(Exception, match="closed"):
            relay.system.post(payload("late"))


class TestClose:
    def test_it_ends_every_watch(self, relay: ThreadRelay, keeps: Keeps) -> None:
        here, child = socket.socketpair()
        ended = Ended(keeps)
        with child:
            relay.watch(here, ended)
            relay.close(DUE)
            assert ended.done.is_set()
            assert here.fileno() == -1

    def test_a_socket_watched_once_closed_is_closed_unread(
        self, relay: ThreadRelay
    ) -> None:
        relay.close(DUE)
        here, child = socket.socketpair()
        on_end = MagicMock()
        relay.watch(here, on_end)
        assert here.fileno() == -1
        child.close()
        on_end.assert_not_called()

    def test_with_no_thread_started_it_returns_at_once(self) -> None:
        relay = ThreadRelay(quiet_lg())
        relay.close(DUE)
        assert relay._io is None  # Private: no thread was started


class ClosesTheRelay(logging.Handler):
    """Closes the relay it handles records for, from its own thread, as a
    handler stopping the runtime does; keeps what the close raised."""

    def __init__(self) -> None:
        super().__init__()
        self.relay: ThreadRelay | None = None
        self.raised: list[BaseException] = []

    def emit(self, record: logging.LogRecord) -> None:
        assert self.relay is not None
        try:
            self.relay.close(DUE)
        except BaseException as e:
            self.raised.append(e)


def test_a_close_from_a_handler_does_not_wait_for_its_own_thread() -> None:
    """On the relay's thread, close() wakes the thread and returns: the thread
    ends once the handler has."""
    lg = quiet_lg()
    handler = ClosesTheRelay()
    lg.addHandler(handler)
    relay = handler.relay = ThreadRelay(lg)
    here, child = socket.socketpair()
    with child:
        relay.watch(here, MagicMock())
        child.sendall(framed(payload("r0")))
        assert relay._io is not None  # Private: the relay's I/O thread
        thread = relay._io._thread
        thread.join(DUE)
    assert not thread.is_alive()
    assert handler.raised == []
