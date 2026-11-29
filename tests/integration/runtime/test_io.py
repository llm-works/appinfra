# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""rt-io: framed connections over socketpairs and timers, served by one
thread; between two connections, against a raw peer socket, and across a
process."""

from __future__ import annotations

import multiprocessing as mp
import os
import queue
import socket
import struct
import threading
import time
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime.chan.errors import ClosedError
from appinfra.runtime.io import IO, LOW_WATER, Conn
from tests.helpers.service.runner import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0

_HEADER = struct.Struct("!I")

Pair = tuple[socket.socket, socket.socket]


@pytest.fixture
def io() -> Iterator[IO]:
    rt_io = IO(MagicMock())
    rt_io.start()
    yield rt_io
    rt_io.stop()


@pytest.fixture
def pair() -> Iterator[Pair]:
    """A socketpair, both ends closed after the test (again, for an end a
    connection closed already)."""
    a, b = socket.socketpair()
    yield a, b
    a.close()
    b.close()


class Inbox:
    """What a connection's callbacks receive: its frames, and its end."""

    def __init__(self) -> None:
        self.frames: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        self.ended = threading.Event()

    def frame(self, payload: bytes) -> None:
        self.frames.put(payload)

    def end(self) -> None:
        self.ended.set()

    def take(self, count: int) -> list[bytes]:
        return [self.frames.get(timeout=DUE) for _ in range(count)]


def opened(io: IO, sock: socket.socket) -> tuple[Conn, Inbox]:
    inbox = Inbox()
    return io.open(sock, inbox.frame, inbox.end), inbox


def framed(*payloads: bytes) -> bytes:
    return b"".join(_HEADER.pack(len(p)) + p for p in payloads)


def read_frames(sock: socket.socket) -> list[bytes]:
    """Every frame on blocking *sock* until EOF."""
    data = bytearray()
    while chunk := sock.recv(1 << 16):
        data += chunk
    frames, at = [], 0
    while at < len(data):
        (size,) = _HEADER.unpack_from(data, at)
        frames.append(bytes(data[at + 4 : at + 4 + size]))
        at += 4 + size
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


class TestBackpressure:
    def test_a_sender_waits_while_the_peer_does_not_read(
        self, io: IO, pair: Pair
    ) -> None:
        """The peer reads nothing: the sender ends up waiting on the
        connection, with more than LOW_WATER bytes queued; reading them
        lets it finish."""
        conn, _ = opened(io, pair[0])
        payload = bytes(1 << 20)
        count = 32  # past the queue's limit and every socket buffer
        sender = threading.Thread(
            target=lambda: [conn.send(payload) for _ in range(count)]
        )
        sender.start()
        # The sender waiting on the condition: the one signal there is
        assert wait_until(lambda: len(conn._cond._waiters) == 1, DUE)  # type: ignore[attr-defined]
        assert sender.is_alive()
        assert conn._buffered > LOW_WATER
        expected = count * (4 + len(payload))
        received = 0
        while received < expected:
            received += len(pair[1].recv(1 << 20))
        sender.join(DUE)
        assert not sender.is_alive()


class TestEnds:
    def test_the_peer_closing_ends_the_connection(self, io: IO, pair: Pair) -> None:
        conn, inbox = opened(io, pair[0])
        pair[1].close()
        assert inbox.ended.wait(DUE)
        assert conn.closed.is_set()

    def test_close_writes_the_frames_sent_before_it(self, io: IO, pair: Pair) -> None:
        conn, inbox = opened(io, pair[0])
        payloads = [b"one", os.urandom(1 << 20), b"three"]
        for p in payloads:
            conn.send(p)
        conn.close()
        assert read_frames(pair[1]) == payloads  # then EOF
        assert inbox.ended.wait(DUE)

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

    def test_a_callback_that_raises_is_logged_and_frames_go_on(
        self, pair: Pair
    ) -> None:
        lg = MagicMock()
        rt_io = IO(lg)
        rt_io.start()
        try:
            conn, _ = opened(rt_io, pair[0])
            seen: queue.SimpleQueue[bytes] = queue.SimpleQueue()

            def on_frame(payload: bytes) -> None:
                seen.put(payload)
                if payload == b"bad":
                    raise RuntimeError("callback bug")

            rt_io.open(pair[1], on_frame, lambda: None)
            conn.send(b"bad")
            conn.send(b"good")
            assert [seen.get(timeout=DUE) for _ in range(2)] == [b"bad", b"good"]
            lg.warning.assert_called()
        finally:
            rt_io.stop()


class TestTimers:
    def test_timers_due_run_in_order_and_a_cancelled_one_does_not(self, io: IO) -> None:
        ran: list[str] = []
        done = threading.Event()
        now = time.monotonic()
        io.call_at(now - 1, lambda: ran.append("second"))
        io.call_at(now - 2, lambda: ran.append("first"))
        io.call_at(now - 1.5, lambda: ran.append("cancelled")).cancel()
        io.call_at(now, done.set)
        assert done.wait(DUE)
        assert ran == ["first", "second"]


# The children run these by name: module level, as the start method needs


def echo(sock: socket.socket) -> None:
    """A child's own rt-io: each frame back with a prefix, until the parent
    closes."""
    rt_io = IO(LoggerFactory.create_root(LogConfig.from_params(level="warning")))
    rt_io.start()
    holder: list[Conn] = []
    conn = rt_io.open(sock, lambda p: holder[0].send(b"echo:" + p), lambda: None)
    holder.append(conn)
    conn.closed.wait()
    rt_io.stop()


def hold(sock: socket.socket) -> None:
    """Keep the end open until killed."""
    sock.recv(1)


class TestAcrossAProcess:
    def test_a_child_answers_over_its_end(self, io: IO, pair: Pair) -> None:
        child = mp.get_context("forkserver").Process(target=echo, args=(pair[1],))
        child.start()
        pair[1].close()  # the child has its copy
        conn, inbox = opened(io, pair[0])
        payloads = [f"{i}".encode() * (i + 1) for i in range(100)]
        for p in payloads:
            conn.send(p)
        assert inbox.take(len(payloads)) == [b"echo:" + p for p in payloads]
        conn.close()
        child.join(DUE)
        assert child.exitcode == 0

    def test_the_peer_process_killed_ends_the_connection(
        self, io: IO, pair: Pair
    ) -> None:
        child = mp.get_context("forkserver").Process(target=hold, args=(pair[1],))
        child.start()
        pair[1].close()
        _, inbox = opened(io, pair[0])
        child.kill()
        child.join(DUE)
        assert inbox.ended.wait(DUE)
