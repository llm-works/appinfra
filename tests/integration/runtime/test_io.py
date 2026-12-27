# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""rt-io: framed connections over socketpairs and timers, served by one
thread; between two connections, against a raw peer socket, and across a
process."""

from __future__ import annotations

import errno
import gc
import itertools
import multiprocessing as mp
import os
import queue
import socket
import struct
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime.chan import io as io_module
from appinfra.runtime.chan.errors import ClosedError
from appinfra.runtime.chan.io import (
    _COMPACT_MIN,
    IO,
    MAX_DIRECT,
    Conn,
    Timer,
)
from appinfra.testing import FakeClock
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# Seconds until a timer is due: the clock moves on by it at once, or under
# --real-clock really passes, long enough that the check before it holds
LATER = 0.5

_HEADER = struct.Struct("!I")
# A payload larger than every socket buffer: part of it waits in the queue
_LARGE = 3 << 20

Pair = tuple[socket.socket, socket.socket]


@pytest.fixture
def pair() -> Iterator[Pair]:
    """A socketpair, both ends closed after the test (again, for an end a
    connection closed already)."""
    a, b = socket.socketpair()
    yield a, b
    a.close()
    b.close()


@pytest.fixture
def io(pair: Pair) -> Iterator[IO]:
    """A started IO, stopped after the test. It takes *pair* so the pair is
    closed after it stops: not under connections it still serves."""
    rt_io = IO(MagicMock())
    rt_io.start()
    yield rt_io
    rt_io.stop()


class Inbox:
    """What a connection's callbacks receive: its frames, and its end."""

    def __init__(self) -> None:
        self.frames: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        self.ended = threading.Event()

    def frame(self, conn: Conn, payload: bytes) -> None:
        self.frames.put(payload)

    def end(self, conn: Conn) -> None:
        self.ended.set()

    def take(self, count: int) -> list[bytes]:
        return [self.frames.get(timeout=DUE) for _ in range(count)]


def opened(io: IO, sock: socket.socket) -> tuple[Conn, Inbox]:
    inbox = Inbox()
    return io.open(sock, inbox.frame, inbox.end), inbox


def framed(*payloads: bytes) -> bytes:
    return b"".join(_HEADER.pack(len(p)) + p for p in payloads)


def read_count(sock: socket.socket, count: int) -> None:
    """Read *count* bytes from *sock*; EOF before them, or a read waiting DUE
    seconds, fails."""
    sock.settimeout(DUE)
    received = 0
    while received < count:
        chunk = sock.recv(1 << 20)
        if not chunk:
            raise AssertionError(f"EOF after {received} of {count} bytes")
        received += len(chunk)


def read_frame(sock: socket.socket) -> bytes:
    """One whole frame's payload from *sock*; EOF before it, or a read
    waiting DUE seconds, fails."""
    sock.settimeout(DUE)
    (size,) = _HEADER.unpack(_read_exactly(sock, _HEADER.size))
    return _read_exactly(sock, size)


def _read_exactly(sock: socket.socket, count: int) -> bytes:
    """*count* bytes from *sock*; EOF before them fails."""
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise AssertionError(f"EOF after {len(data)} of {count} bytes")
        data += chunk
    return bytes(data)


def read_all(sock: socket.socket) -> bytes:
    """Every byte on *sock* until EOF; a read waiting DUE seconds fails."""
    sock.settimeout(DUE)
    data = bytearray()
    while chunk := sock.recv(1 << 16):
        data += chunk
    return bytes(data)


def read_frames(sock: socket.socket) -> list[bytes]:
    """Every frame on *sock* until EOF; a read waiting DUE seconds fails."""
    sock.settimeout(DUE)
    data = bytearray()
    while chunk := sock.recv(1 << 16):
        data += chunk
    frames, at = [], 0
    while at < len(data):
        if len(data) - at < _HEADER.size:
            raise AssertionError(f"truncated header at byte {at}")
        (size,) = _HEADER.unpack_from(data, at)
        end = at + _HEADER.size + size
        if end > len(data):
            read = len(data) - at - _HEADER.size
            raise AssertionError(
                f"truncated frame at byte {at}: {size} declared, {read} read"
            )
        frames.append(bytes(data[at + _HEADER.size : end]))
        at = end
    return frames


class TestFrames:
    def test_frames_arrive_in_order_whatever_their_size(
        self, io: IO, pair: Pair
    ) -> None:
        conn, _ = opened(io, pair[0])
        _, inbox = opened(io, pair[1])
        payloads = [os.urandom(n) for n in (0, 1, 7, 4096, 65537, 300_000)] * 5
        for p in payloads:
            conn.send(p)
        assert inbox.take(len(payloads)) == payloads

    def test_a_frame_larger_than_every_buffer_arrives_whole(
        self, io: IO, pair: Pair
    ) -> None:
        conn, _ = opened(io, pair[0])
        _, inbox = opened(io, pair[1])
        payload = os.urandom(8 << 20)
        conn.send(payload)
        assert inbox.take(1) == [payload]

    def test_socket_buffers_are_raised(self, io: IO, pair: Pair) -> None:
        """Both buffers are asked for at open(): past macOS's 8 KiB default
        for an AF_UNIX stream, under any kernel cap. Linux's default passes
        on its own; macOS fails if the request is lost."""
        conn, _ = opened(io, pair[0])
        for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            assert conn._sock.getsockopt(socket.SOL_SOCKET, option) >= 64 << 10

    def test_a_callback_answers_on_the_conn_it_is_given(
        self, io: IO, pair: Pair
    ) -> None:
        """A frame already waiting when open() is called can be delivered
        before open() returns: the callback gets its Conn, the one open()
        returns, and answers on it."""
        pair[1].sendall(framed(b"ping"))
        given: list[Conn] = []

        def on_frame(conn: Conn, payload: bytes) -> None:
            given.append(conn)
            conn.send(b"echo:" + payload)

        conn = io.open(pair[0], on_frame, lambda c: None)
        assert read_frame(pair[1]) == b"echo:ping"
        assert given == [conn]

    def test_bytes_that_come_one_at_a_time_are_reassembled(
        self, io: IO, pair: Pair
    ) -> None:
        _, inbox = opened(io, pair[0])
        payloads = [b"x", b"", b"hello world"]
        for byte in framed(*payloads):
            pair[1].sendall(bytes([byte]))
        assert inbox.take(len(payloads)) == payloads

    def test_sends_from_many_threads_keep_each_threads_order(
        self, io: IO, pair: Pair
    ) -> None:
        conn, _ = opened(io, pair[0])
        _, inbox = opened(io, pair[1])
        threads, count = 8, 500

        def send_all(t: int) -> None:
            for i in range(count):
                conn.send(f"{t}:{i}".encode())

        senders = [threading.Thread(target=send_all, args=(t,)) for t in range(threads)]
        for s in senders:
            s.start()
        got = [f.decode().split(":") for f in inbox.take(threads * count)]
        for t in range(threads):
            assert [int(i) for tt, i in got if tt == str(t)] == list(range(count))

    def test_a_frame_goes_in_one_write(self, io: IO) -> None:
        """Header and payload together: a peer reading the moment its socket
        turns readable gets the whole frame, never a header alone (a child
        reading the Stop its parent sent before it started)."""
        mine, peer = socket.socketpair()
        writes = Recording(mine)
        try:
            conn, _ = opened(io, writes)
            payloads = [b"stop", os.urandom(100)]
            for p in payloads:
                conn.send(p)
            assert [read_frame(peer) for _ in payloads] == payloads
            frame_ends = set(
                itertools.accumulate(_HEADER.size + len(p) for p in payloads)
            )
            assert set(itertools.accumulate(writes.sizes)) <= frame_ends
        finally:
            peer.close()

    def test_frames_sent_from_the_thread_go_in_one_write_of_their_round(
        self, io: IO, pair: Pair
    ) -> None:
        """Without the selector asked whether the socket takes bytes."""
        mine, peer = socket.socketpair()
        writes = Recording(mine)
        try:
            conn, _ = opened(io, writes)
            asked = io._interest = MagicMock(wraps=io._interest)  # type: ignore[method-assign]  # Private
            io.call_soon(lambda: [conn.send(p) for p in (b"a", b"b", b"c")])
            assert [read_frame(peer) for _ in range(3)] == [b"a", b"b", b"c"]
            # The thread records a write after making it: a call handed in
            # now runs in a later round, once this one's write is recorded
            written = threading.Event()
            io.call_soon(written.set)
            assert written.wait(DUE)
            assert writes.sizes == [3 * (_HEADER.size + 1)]
            assert not asked.called
        finally:
            peer.close()

    def test_a_hot_thread_runs_a_call_it_was_not_woken_for(
        self, io: IO, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Within _HOT seconds of traffic it polls: call_soon() writes no wake byte."""
        monkeypatch.setattr(io_module, "_HOT", 3600.0)
        hot, ran = threading.Event(), threading.Event()
        # The second call runs a round after the first: the thread is hot by then
        io.call_soon(lambda: io.call_soon(hot.set))
        assert hot.wait(DUE)
        # Private: the socket call_soon() wakes it by
        wake = io._wake_w = MagicMock(wraps=io._wake_w)
        io.call_soon(ran.set)
        assert ran.wait(DUE)
        assert not wake.send.called

    def test_a_frame_is_written_by_its_sender_with_no_hand_to_the_thread(
        self, io: IO, pair: Pair
    ) -> None:
        mine, peer = pair
        conn, _ = opened(io, mine)
        handed = io.call_soon = MagicMock(wraps=io.call_soon)  # type: ignore[method-assign]
        assert conn.send_now(b"now")
        assert read_frame(peer) == b"now"
        assert not handed.called

    def test_what_the_socket_does_not_take_from_its_sender_the_thread_writes(
        self, io: IO
    ) -> None:
        mine, peer = socket.socketpair()
        writes = Recording(mine, limit=3)
        try:
            conn, _ = opened(io, writes)
            assert conn.send_now(b"hello world")
            conn.send(b"after")  # behind the rest of it
            assert [read_frame(peer), read_frame(peer)] == [b"hello world", b"after"]
        finally:
            peer.close()

    def test_a_frame_sent_as_a_round_ends_its_write_is_written_the_next_round(
        self, io: IO, pair: Pair
    ) -> None:
        """Sent by a callback the end-of-round write runs (here a close), with
        nothing else queued: the thread does not wait for other traffic."""
        mine, peer = pair
        b_mine, b_peer = socket.socketpair()
        try:
            b, _ = opened(io, b_mine)
            mine.shutdown(socket.SHUT_WR)  # its next write fails, unread
            a = io.open(mine, lambda conn, payload: None, lambda conn: b.send(b"after"))
            io.call_soon(lambda: a.send(b"lost"))
            assert read_frame(b_peer) == b"after"
        finally:
            b_peer.close()

    def test_a_sender_writes_no_frame_ahead_of_queued_bytes_or_too_long_or_closed(
        self, io: IO, pair: Pair
    ) -> None:
        mine, peer = pair
        conn, _ = opened(io, mine)
        assert not conn.send_now(bytes(MAX_DIRECT + 1))
        held = threading.Event()
        io.call_soon(lambda: held.wait(DUE))  # the thread writes nothing meanwhile
        try:
            conn.send(b"queued")
            assert not conn.send_now(b"behind")
        finally:
            held.set()
        assert read_frame(peer) == b"queued"
        conn.close()
        assert conn.closed.wait(DUE)
        assert not conn.send_now(b"late")

    def test_frames_written_a_few_bytes_at_a_time_arrive_whole(self, io: IO) -> None:
        """Every write stops partway: each resumes where the last one ended,
        inside a header, a payload or between frames."""
        mine, peer = socket.socketpair()
        writes = Recording(mine, limit=3)
        try:
            conn, _ = opened(io, writes)
            payloads = [b"", b"a", b"hello world", os.urandom(1000)]
            for p in payloads:
                conn.send(p)
            assert [read_frame(peer) for _ in payloads] == payloads
            assert max(writes.sizes) <= 3
        finally:
            peer.close()


class Recording(socket.socket):
    """A socket that records how many bytes each write call took, and takes
    *limit* at most per call when given one."""

    def __init__(self, sock: socket.socket, limit: int | None = None) -> None:
        super().__init__(fileno=sock.detach())
        self.sizes: list[int] = []
        self._limit = limit

    def send(self, data: Any, flags: int = 0) -> int:
        return self._write([data])

    def sendmsg(self, buffers: Any, *rest: Any) -> int:
        return self._write(list(buffers))

    def _write(self, buffers: list[Any]) -> int:
        data = b"".join(bytes(b) for b in buffers)
        if self._limit is not None:
            data = data[: self._limit]
        n = super().send(data)
        self.sizes.append(n)
        return n


class TestEnds:
    def test_the_peer_closing_ends_the_connection(self, io: IO, pair: Pair) -> None:
        conn, inbox = opened(io, pair[0])
        pair[1].close()
        assert inbox.ended.wait(DUE)
        assert conn.closed.is_set()

    def test_a_write_to_a_peer_gone_still_delivers_what_it_sent(
        self, io: IO, pair: Pair
    ) -> None:
        """The peer sends a frame and closes; the connection writes before
        it reads, as when the selector saw the socket writable before the
        frame came: the write fails, and the peer's frame is delivered all
        the same, then the end. The thread is held while the peer goes, and
        the write is made in that same call, ahead of any read."""
        conn, inbox = opened(io, pair[0])
        registered = threading.Event()
        io.call_soon(registered.set)  # after the connection's registration
        assert registered.wait(DUE)
        held, gate = threading.Event(), threading.Event()

        def write_first() -> None:
            held.set()
            gate.wait(DUE)
            conn._on_writable()  # Private: the write ahead of the read

        io.call_soon(write_first)
        assert held.wait(DUE)
        pair[1].sendall(framed(b"last"))
        pair[1].close()
        conn.send(b"unread")
        gate.set()
        assert inbox.take(1) == [b"last"]
        assert inbox.ended.wait(DUE)

    def test_a_partial_frame_is_released_on_close(self, io: IO, pair: Pair) -> None:
        """The peer ends partway through a frame: the closed connection keeps
        none of its bytes."""
        conn, inbox = opened(io, pair[0])
        pair[1].sendall(_HEADER.pack(1 << 20) + bytes(1 << 10))
        pair[1].close()
        assert inbox.ended.wait(DUE)
        assert len(conn._in) == 0

    def test_a_flush_then_close_writes_the_frames_sent_before_it(
        self, io: IO, pair: Pair
    ) -> None:
        conn, inbox = opened(io, pair[0])
        payloads = [b"one", os.urandom(1 << 20), b"three"]
        for p in payloads:
            conn.send(p)
        frames: list[bytes] = []
        reader = threading.Thread(target=lambda: frames.extend(read_frames(pair[1])))
        reader.start()  # the peer reads as the flush writes
        assert conn.flush()
        conn.close()
        reader.join(DUE)
        assert frames == payloads  # then EOF
        assert inbox.ended.wait(DUE)

    def test_close_drops_what_is_not_written(self, io: IO, pair: Pair) -> None:
        """The peer reads nothing until the close: what the socket did not
        take is dropped, and the peer reads EOF after the rest."""
        conn, inbox = opened(io, pair[0])
        payload = os.urandom(_LARGE)  # more than the socket holds
        conn.send(payload)
        conn.close()
        assert inbox.ended.wait(DUE)
        assert len(read_all(pair[1])) < _HEADER.size + len(payload)

    def test_flush_waits_until_what_was_queued_is_written(
        self, io: IO, pair: Pair
    ) -> None:
        conn, _ = opened(io, pair[0])
        payload = os.urandom(_LARGE)  # more than the socket holds
        conn.send(payload)
        reader = threading.Thread(
            target=read_count, args=(pair[1], _HEADER.size + len(payload))
        )
        reader.start()
        assert conn.flush()
        reader.join(DUE)
        assert not reader.is_alive()

    def test_a_flush_the_close_cuts_short_is_false(self, io: IO, pair: Pair) -> None:
        conn, _ = opened(io, pair[0])
        conn.send(os.urandom(_LARGE))  # the peer reads none
        flushed: list[bool] = []
        flusher = threading.Thread(target=lambda: flushed.append(conn.flush()))
        flusher.start()
        assert wait_until(lambda: conn._flushing == 1)  # Private: it waits
        conn.close()
        flusher.join(DUE)
        assert flushed == [False]

    def test_a_flush_after_the_close_is_false(self, io: IO, pair: Pair) -> None:
        """What was queued was dropped by the close, not written."""
        conn, _ = opened(io, pair[0])
        conn.send(os.urandom(_LARGE))  # the peer reads none
        conn.close()
        assert conn.closed.wait(DUE)
        assert conn.flush() is False

    def test_a_flush_on_the_thread_is_refused(self, io: IO, pair: Pair) -> None:
        conn, _ = opened(io, pair[0])
        raised: list[BaseException] = []
        done = threading.Event()

        def flush() -> None:
            try:
                conn.flush()
            except RuntimeError as e:
                raised.append(e)
            done.set()

        io.call_soon(flush)
        assert done.wait(DUE)
        assert len(raised) == 1

    def test_a_send_after_close_raises(self, io: IO, pair: Pair) -> None:
        conn, inbox = opened(io, pair[0])
        conn.close()
        with pytest.raises(ClosedError):
            conn.send(b"late")
        assert inbox.ended.wait(DUE)

    def test_stop_closes_every_connection(self, pair: Pair) -> None:
        rt_io = IO(MagicMock())
        rt_io.start()
        conn, inbox = opened(rt_io, pair[0])
        rt_io.stop()
        assert inbox.ended.wait(DUE)
        assert conn.closed.is_set()

    def test_stop_drops_what_is_not_written(self, pair: Pair) -> None:
        """The peer reads nothing until the stop: the bytes the socket did
        not take are dropped, and the peer reads EOF after the rest."""
        rt_io = IO(MagicMock())
        rt_io.start()
        conn, _ = opened(rt_io, pair[0])
        payload = os.urandom(_LARGE)  # more than the socket holds
        conn.send(payload)
        rt_io.stop()
        assert conn.closed.is_set()
        assert len(read_all(pair[1])) < _HEADER.size + len(payload)

    def test_a_conn_whose_registration_fails_is_closed(
        self, io: IO, pair: Pair
    ) -> None:
        """The selector refuses the socket (epoll's watch limit, say): the
        connection closes and says so, rather than waiting unserved."""

        def refuse(*args: object) -> None:
            raise OSError(errno.ENOSPC, "no space for another watch")

        io._selector.register = refuse  # type: ignore[method-assign]
        conn, inbox = opened(io, pair[0])
        assert inbox.ended.wait(DUE)
        assert conn.closed.is_set()
        with pytest.raises(ClosedError):
            conn.send(b"unserved")

    def test_open_after_stop_raises(self, pair: Pair) -> None:
        """A stopped IO serves nothing more: the socket stays the caller's."""
        rt_io = IO(MagicMock())
        rt_io.start()
        rt_io.stop()
        with pytest.raises(ClosedError):
            rt_io.open(pair[0], lambda c, p: None, lambda c: None)
        assert pair[0].fileno() >= 0

    def test_a_callback_that_raises_is_logged_and_frames_go_on(
        self, pair: Pair
    ) -> None:
        lg = MagicMock()
        rt_io = IO(lg)
        rt_io.start()
        try:
            conn, _ = opened(rt_io, pair[0])
            seen: queue.SimpleQueue[bytes] = queue.SimpleQueue()

            def on_frame(conn: Conn, payload: bytes) -> None:
                seen.put(payload)
                if payload == b"bad":
                    raise RuntimeError("callback bug")

            rt_io.open(pair[1], on_frame, lambda c: None)
            conn.send(b"bad")
            conn.send(b"good")
            assert [seen.get(timeout=DUE) for _ in range(2)] == [b"bad", b"good"]
            lg.warning.assert_called()
        finally:
            rt_io.stop()


class TestWaitedCalls:
    def test_a_waited_call_runs_and_is_true(self, io: IO) -> None:
        ran: list[bool] = []
        assert io.call_and_wait(lambda: ran.append(io.on_thread()))
        assert ran == [True]

    def test_a_waited_call_after_the_thread_ends_is_false(self) -> None:
        rt_io = IO(MagicMock())
        rt_io.start()
        rt_io.stop()
        ran: list[bool] = []
        assert not rt_io.call_and_wait(lambda: ran.append(True))
        assert not ran

    def test_an_at_end_from_an_end_callback_is_run_or_refused(self) -> None:
        rt_io = IO(MagicMock())
        rt_io.start()
        ran: list[str] = []
        taken: list[bool] = []
        assert rt_io.at_end(
            lambda: taken.append(rt_io.at_end(lambda: ran.append("2nd")))
        )
        assert rt_io.stop()
        assert taken == [False] or ran == ["2nd"]

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    @pytest.mark.parametrize("end_raises", [False, True], ids=["ends", "end raises"])
    def test_a_waited_call_the_thread_ends_ahead_of_is_false(
        self, end_raises: bool
    ) -> None:
        """Queued behind a call that ends the thread: it never runs, and its
        wait ends with the thread, though an end callback raises SystemExit;
        the end callbacks after it run too."""
        rt_io = IO(MagicMock())
        rt_io.start()
        go = threading.Event()
        after: list[bool] = []
        if end_raises:

            def end_exits() -> None:
                raise SystemExit

            rt_io.at_end(end_exits)
            rt_io.at_end(lambda: after.append(True))

        def end_thread() -> None:
            go.wait(DUE)
            raise SystemExit  # past guarded(): ends the thread

        rt_io.call_soon(end_thread)
        got: queue.SimpleQueue[bool] = queue.SimpleQueue()
        ran: list[bool] = []

        def waited() -> None:
            got.put(rt_io.call_and_wait(lambda: ran.append(True)))

        threading.Thread(target=waited, daemon=True).start()
        assert wait_until(lambda: rt_io._calls.qsize() == 1)  # Private: queued
        go.set()
        assert got.get(timeout=DUE) is False
        assert not ran
        rt_io._thread.join(DUE)  # Private: its SystemExit is this test's
        assert after == ([True] if end_raises else [])

    def test_a_waited_call_on_the_thread_is_refused(self, io: IO) -> None:
        raised: queue.SimpleQueue[BaseException | None] = queue.SimpleQueue()

        def on_thread() -> None:
            try:
                io.call_and_wait(lambda: None)
                raised.put(None)
            except BaseException as e:
                raised.put(e)

        io.call_soon(on_thread)
        assert isinstance(raised.get(timeout=DUE), RuntimeError)


class TestTimers:
    def test_timers_due_run_in_order_and_a_cancelled_one_does_not(
        self, io: IO, fake_clock: FakeClock
    ) -> None:
        """Set on the thread in one callback, so all are on the heap in the
        same round; the callback then waits while another thread cancels
        one. Due already, set one by one from off the thread, they could
        run a round apart, in the order set."""
        fake_clock.patch("appinfra.runtime.chan.io", __name__)
        ran: list[str] = []
        done, set_up, gate = threading.Event(), threading.Event(), threading.Event()
        timers: list[Timer] = []

        def set_timers() -> None:
            now = time.monotonic()
            io.call_at(now - 1, lambda: ran.append("second"))
            io.call_at(now - 2, lambda: ran.append("first"))
            timers.append(io.call_at(now - 1.5, lambda: ran.append("cancelled")))
            io.call_at(now, done.set)
            set_up.set()
            gate.wait(DUE)

        io.call_soon(set_timers)
        assert set_up.wait(DUE)
        timers[0].cancel()  # from off the thread, before it runs
        gate.set()
        assert done.wait(DUE)
        assert ran == ["first", "second"]

    def test_cancel_says_whether_it_stopped_the_callback(
        self, io: IO, fake_clock: FakeClock
    ) -> None:
        """Cancelled before it is due: True, and it never runs, the clock past
        it. Cancelled after it ran: False."""
        fake_clock.patch("appinfra.runtime.chan.io", __name__)
        later_ran, due_ran, probed = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        later = io.call_at(time.monotonic() + LATER, later_ran.set)
        assert later.cancel() is True
        due = io.call_at(time.monotonic() - 1, due_ran.set)
        assert due_ran.wait(DUE)
        assert due.cancel() is False
        fake_clock.sleep(LATER)
        io.call_soon(probed.set)  # a round with the clock past the cancelled one
        assert probed.wait(DUE)
        io.call_soon(probed.clear)  # and its timer pass done
        assert wait_until(lambda: not probed.is_set(), DUE)
        assert not later_ran.is_set()

    def test_timers_due_together_run_in_the_order_set(self, io: IO) -> None:
        """A, set from another thread while the thread is held, before B,
        set on the thread for the same time: A runs first."""
        ran: list[str] = []
        held, gate, done = threading.Event(), threading.Event(), threading.Event()
        when = time.monotonic() - 1

        def on_thread() -> None:
            held.set()
            gate.wait(DUE)
            io.call_at(when, lambda: ran.append("B"))
            io.call_at(when, done.set)

        io.call_soon(on_thread)
        assert held.wait(DUE)
        io.call_at(when, lambda: ran.append("A"))
        gate.set()
        assert done.wait(DUE)
        assert ran == ["A", "B"]

    def test_a_timer_far_ahead_does_not_end_the_thread(
        self, io: IO, pair: Pair
    ) -> None:
        """30 days is past what epoll can wait at once: the thread waits in
        steps and goes on serving."""
        io.call_at(time.monotonic() + 30 * 86400, lambda: None)
        conn, _ = opened(io, pair[0])
        _, inbox = opened(io, pair[1])
        conn.send(b"still served")
        assert inbox.take(1) == [b"still served"]

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_conn_still_pending_when_the_thread_ends_is_closed(
        self, pair: Pair
    ) -> None:
        """A call opens a connection, then ends the thread before its
        registration runs: the connection is closed all the same."""
        rt_io = IO(MagicMock())
        rt_io.start()
        opened_: list[Conn] = []
        ended = threading.Event()

        def open_then_exit() -> None:
            opened_.append(
                rt_io.open(pair[0], lambda c, p: None, lambda c: ended.set())
            )
            raise SystemExit  # past guarded(): ends the thread

        rt_io.call_soon(open_then_exit)
        rt_io._thread.join(DUE)
        assert not rt_io._thread.is_alive()
        assert opened_[0].closed.is_set()
        assert ended.is_set()
        assert pair[0].fileno() == -1

    def test_stop_from_a_callback_returns(self, pair: Pair) -> None:
        """A callback that stops its IO goes on past stop(), and the thread
        ends once it returns."""
        rt_io = IO(MagicMock())
        rt_io.start()
        after = threading.Event()

        def on_frame(conn: Conn, payload: bytes) -> None:
            rt_io.stop()
            after.set()

        rt_io.open(pair[0], on_frame, lambda c: None)
        pair[1].sendall(framed(b"stop"))
        assert after.wait(DUE)
        rt_io._thread.join(DUE)
        assert not rt_io._thread.is_alive()

    def test_calls_after_the_thread_ends_are_dropped(self) -> None:
        """Nothing runs a call handed in once the thread has ended: it is not
        kept, nor what it holds."""
        rt_io = IO(MagicMock())
        rt_io.start()
        rt_io.stop()
        for _ in range(10):
            rt_io.call_soon(lambda: None)
        assert rt_io._calls.qsize() == 0

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_open_after_the_thread_ends_raises(self, pair: Pair) -> None:
        """The thread ended on an error, not stop(): open() refuses, rather
        than return a connection nothing serves."""
        rt_io = IO(MagicMock())

        def fail() -> None:
            raise RuntimeError("loop bug")

        rt_io._run_timers = fail  # type: ignore[method-assign]
        rt_io.start()
        rt_io.call_soon(lambda: None)  # a round, so the loop reaches fail()
        rt_io._thread.join(DUE)
        assert not rt_io._thread.is_alive()
        with pytest.raises(ClosedError):
            rt_io.open(pair[0], lambda c, p: None, lambda c: None)

    def test_stop_during_a_timer_drops_the_next_due_one(self) -> None:
        """A, due, stops the IO; B, due in the same pass, does not run."""
        rt_io = IO(MagicMock())
        rt_io.start()
        b_ran = threading.Event()

        def set_timers() -> None:
            when = time.monotonic() - 1
            rt_io.call_at(when, rt_io.stop)
            rt_io.call_at(when, b_ran.set)

        rt_io.call_soon(set_timers)
        rt_io._thread.join(DUE)
        assert not rt_io._thread.is_alive()
        assert not b_ran.is_set()

    def test_stop_drops_timers_due_in_its_round(self, pair: Pair) -> None:
        """A timer due in the round that handles stop() does not run: the
        thread is held inside a call while the timer and the stop are
        queued, so both are taken in the next round."""
        rt_io = IO(MagicMock())
        rt_io.start()
        ran, held, gate = threading.Event(), threading.Event(), threading.Event()
        rt_io.call_soon(lambda: (held.set(), gate.wait(DUE)))
        assert held.wait(DUE)  # past this round's count of calls
        rt_io.call_at(time.monotonic() - 1, ran.set)
        stopper = threading.Thread(target=rt_io.stop)
        stopper.start()
        assert wait_until(lambda: rt_io._stopped, DUE)
        with rt_io._lock:  # stop() holds it until _stop is queued
            pass
        gate.set()
        stopper.join(DUE)
        assert not stopper.is_alive()
        assert not ran.is_set()

    def test_a_timer_runs_once_due_not_before(
        self, io: IO, fake_clock: FakeClock
    ) -> None:
        """A timer runs once the clock reaches it, and not before: its
        callback records the time it ran, on either clock, however late the
        test thread is."""
        fake_clock.patch("appinfra.runtime.chan.io", __name__)
        set_up, later_ran = threading.Event(), threading.Event()
        ran_at: list[float] = []
        whens: list[float] = []

        def later() -> None:
            ran_at.append(time.monotonic())
            later_ran.set()

        def set_timer() -> None:
            whens.append(time.monotonic() + LATER)
            io.call_at(whens[0], later)
            set_up.set()

        io.call_soon(set_timer)
        assert set_up.wait(DUE)  # the clock moves on only once the timer is set
        fake_clock.sleep(LATER)
        io.call_soon(lambda: None)  # wake the select, timed on the real clock
        assert later_ran.wait(DUE)
        assert ran_at[0] >= whens[0]  # never before it was due

    def test_cancelled_timers_do_not_pile_up(self, io: IO) -> None:
        """Timers far ahead, each cancelled once set, as calls that settle
        long before their deadline, behind a live one due sooner: the heap
        keeps about as many as are live, not every one set. Cancelled ones
        at the top of the heap are dropped as the thread waits; these are
        never at its top."""
        live = io.call_at(time.monotonic() + 1800, lambda: None)
        for _ in range(1000):
            io.call_at(time.monotonic() + 3600, lambda: None).cancel()
        sizes: list[int] = []
        measured = threading.Event()
        io.call_soon(lambda: (sizes.append(len(io._timers)), measured.set()))
        assert measured.wait(DUE)
        assert sizes[0] <= 2 * _COMPACT_MIN
        assert not live.cancelled

    def test_a_cancelled_timer_lets_go_of_its_callback(self, io: IO) -> None:
        """What the callback holds is freed at the cancel, not when the
        timer would have been due."""

        class Held:
            pass

        held = [Held()]
        gone = weakref.ref(held[0])
        timer = io.call_at(time.monotonic() + 3600, held.clear)
        del held
        timer.cancel()
        gc.collect()
        assert gone() is None


# The children run these by name: module level, as the start method needs


def echo(sock: socket.socket) -> None:
    """A child's own rt-io: each frame back with a prefix, until the parent
    closes."""
    rt_io = IO(LoggerFactory.create_root(LogConfig.from_params(level="warning")))
    rt_io.start()
    conn = rt_io.open(sock, lambda c, p: c.send(b"echo:" + p), lambda c: None)
    conn.closed.wait()
    rt_io.stop()


def hold(sock: socket.socket) -> None:
    """Keep the end open until killed."""
    sock.recv(1)


@contextmanager
def spawned(
    target: Callable[[socket.socket], None], sock: socket.socket
) -> Iterator[mp.Process]:
    """A forkserver child running *target* on its copy of *sock*; whatever the
    test does, the child is joined, and killed if still alive after DUE."""
    child = mp.get_context("forkserver").Process(target=target, args=(sock,))
    child.start()
    sock.close()  # the child has its copy
    try:
        yield child
    finally:
        child.join(DUE)
        if child.is_alive():
            child.kill()
            child.join(DUE)


class TestAcrossAProcess:
    def test_a_child_answers_over_its_end(self, io: IO, pair: Pair) -> None:
        with spawned(echo, pair[1]) as child:
            conn, inbox = opened(io, pair[0])
            payloads = [f"{i}".encode() * (i + 1) for i in range(100)]
            for p in payloads:
                conn.send(p)
            assert inbox.take(len(payloads)) == [b"echo:" + p for p in payloads]
            conn.close()
        assert child.exitcode == 0

    def test_the_peer_process_killed_ends_the_connection(
        self, io: IO, pair: Pair
    ) -> None:
        with spawned(hold, pair[1]) as child:
            _, inbox = opened(io, pair[0])
            child.kill()
            child.join(DUE)
            assert inbox.ended.wait(DUE)

    def test_a_childs_sentinel_is_ready_once_it_exits(self, io: IO, pair: Pair) -> None:
        with spawned(hold, pair[1]) as child:
            watched = Watched()
            io.watch(child.sentinel, watched.ready, watched.shut)
            served(io)
            assert not watched.ready_set.is_set()  # alive: not readable
            child.kill()
            assert watched.ready_set.wait(DUE)


class Watched:
    """A watch's two callbacks, recorded."""

    def __init__(self) -> None:
        self.ready_set, self.shut_set = threading.Event(), threading.Event()
        self.calls: list[str] = []

    def ready(self) -> None:
        self.calls.append("ready")
        self.ready_set.set()

    def shut(self) -> None:
        self.calls.append("shut")
        self.shut_set.set()


def served(io: IO) -> None:
    """Return once rt-io has run a round past what was handed it so far: a
    watch registered then, and its descriptor seen by a select."""
    done = threading.Event()
    io.call_soon(lambda: io.call_soon(done.set))
    assert done.wait(DUE)


class TestWatch:
    def test_a_readable_descriptor_is_ready_once(self, io: IO) -> None:
        r, w = os.pipe()
        try:
            watched = Watched()
            io.watch(r, watched.ready, watched.shut)
            served(io)
            assert watched.calls == []  # nothing to read yet
            os.write(w, b"x")
            assert watched.ready_set.wait(DUE)
            os.write(w, b"y")  # watched no more
            served(io)
            assert watched.calls == ["ready"]
        finally:
            os.close(r)
            os.close(w)

    def test_a_watch_pending_when_the_thread_ends_is_shut(self) -> None:
        rt_io = IO(MagicMock())
        rt_io.start()
        r, w = os.pipe()
        try:
            watched = Watched()
            rt_io.watch(r, watched.ready, watched.shut)
            rt_io.stop(DUE)
            assert watched.calls == ["shut"]
        finally:
            os.close(r)
            os.close(w)

    def test_a_watch_after_stop_raises(self) -> None:
        rt_io = IO(MagicMock())
        rt_io.start()
        rt_io.stop(DUE)
        with pytest.raises(ClosedError):
            rt_io.watch(0, lambda: None, lambda: None)

    def test_a_watch_whose_registration_fails_is_shut(self, io: IO) -> None:
        r, w = os.pipe()
        os.close(r)
        os.close(w)
        watched = Watched()
        io.watch(r, watched.ready, watched.shut)  # closed: the selector refuses
        assert watched.shut_set.wait(DUE)
        assert watched.calls == ["shut"]

    def test_a_second_watch_of_a_watched_descriptor_is_shut(self, io: IO) -> None:
        """The selector refuses a descriptor it already holds: the second watch
        is shut at once, and the first goes on watching."""
        r, w = os.pipe()
        try:
            first, second = Watched(), Watched()
            io.watch(r, first.ready, first.shut)
            io.watch(r, second.ready, second.shut)
            assert second.shut_set.wait(DUE)
            os.write(w, b"x")
            assert first.ready_set.wait(DUE)
            assert (first.calls, second.calls) == (["ready"], ["shut"])
        finally:
            os.close(r)
            os.close(w)
