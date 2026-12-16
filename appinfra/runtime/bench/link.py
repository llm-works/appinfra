# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Measure what a value costs to send to a Chan homed in another process: by
send(), which the home answers, and by post(), which it does not. Two baselines
on the same machine stand next to them: a multiprocessing.Queue, and a blocking
ping-pong over a socket pair, the least a round trip between two processes
costs.
"""

from __future__ import annotations

import functools
import pickle
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from multiprocessing.context import ForkServerContext, SpawnContext
from multiprocessing.queues import Queue
from typing import Any, cast

from ..chan import Chan
from ..core.runtime import Runtime, process_context
from ..core.task import Target
from .measure import cancel_all, check_count

# Seconds a child may take to start, or one step of a measurement to end
DUE = 120.0
# Of the Chan send() is measured on: its child takes values faster than they come
CAPACITY = 256
_HEAD = struct.Struct("!I")


@dataclass(frozen=True)
class Stream:
    """Values sent one way to another process: the seconds each took its
    sender, and how many per second the other process had taken at the end."""

    sender: float
    delivered: float


@dataclass(frozen=True)
class LinkRates:
    """A Chan homed in a child, sent to by send() and by post(), next to a
    multiprocessing.Queue, and the least seconds a round trip over a socket
    takes; for values of *size* bytes."""

    send: Stream
    post: Stream
    queue: Stream
    least_round_trip: float
    size: int


def link_rates(tasks: Runtime, count: int, size: int = 200) -> LinkRates:
    """What *count* values of *size* bytes cost to send from this thread to a
    process task's child on *tasks*, each way of LinkRates in turn."""
    check_count(count)
    value = bytes(size)
    return LinkRates(
        send=_chan_stream(tasks, count, value, CAPACITY),
        post=_chan_stream(tasks, count, value, None),
        queue=_queue_stream(count, value),
        least_round_trip=_socket_round_trip(count, value),
        size=size,
    )


def _stream(count: int, put: Callable[[], Any], taken: Callable[[], Any]) -> Stream:
    """*count* calls of *put*, then *taken*, which returns once the other
    process has taken them all."""
    began = time.perf_counter()
    for _ in range(count):
        put()
    sent = time.perf_counter()
    taken()
    return Stream((sent - began) / count, count / (time.perf_counter() - began))


def take(
    handover: Chan[Chan[bytes]], done: Chan[bool], capacity: int | None, count: int
) -> None:
    """In the child: home a Chan of *capacity*, hand it over on *handover*, and
    take *count* values from it; then say so on *done*."""
    values: Chan[bytes] = Chan(capacity)
    handover.send(values, timeout=DUE)
    for _ in range(count):
        values.recv(timeout=DUE)
    done.send(True, timeout=DUE)


def _chan_stream(
    tasks: Runtime, count: int, value: bytes, capacity: int | None
) -> Stream:
    """*count* values to a Chan of *capacity* homed in a child: by post() if it
    has none, else by send()."""
    handover: Chan[Chan[bytes]] = Chan(1)
    done: Chan[bool] = Chan(1)
    taking = tasks.spawn(take, handover, done, capacity, count, target=Target.ISOLATED)
    try:
        values = handover.recv(timeout=DUE)
        if capacity is None:
            put: Callable[[], Any] = functools.partial(values.post, value)
        else:
            put = functools.partial(values.send, value, DUE)
        stream = _stream(count, put, functools.partial(done.recv, DUE))
    except BaseException:
        cancel_all([taking])
        raise
    taking.wait(timeout=DUE)
    return stream


def _context() -> ForkServerContext | SpawnContext:
    """The context the runtime starts its children in: one whose kind starts
    processes."""
    return cast("ForkServerContext | SpawnContext", process_context())


def take_queue(values: Queue[bytes], done: Queue[bool], count: int) -> None:
    """In the child: say on *done* that it runs, take *count* values, and say
    so again."""
    done.put(True)
    for _ in range(count):
        values.get()
    done.put(True)


def _queue_stream(count: int, value: bytes) -> Stream:
    """*count* values to a multiprocessing.Queue a child takes from, started
    as the runtime starts its children."""
    context = _context()
    values: Queue[bytes] = context.Queue()
    done: Queue[bool] = context.Queue()
    taking = context.Process(target=take_queue, args=(values, done, count))
    taking.start()
    try:
        done.get(timeout=DUE)  # the child runs: its start is not measured
        put = functools.partial(values.put, value)
        stream = _stream(count, put, functools.partial(done.get, timeout=DUE))
    except BaseException:
        taking.kill()
        # The values still on their way go nowhere: not waited for at exit
        values.cancel_join_thread()
        raise
    finally:
        taking.join(DUE)
    return stream


def _send_frame(sock: socket.socket, value: Any) -> None:
    """Send *value*, pickled, behind its length."""
    data = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
    sock.sendall(_HEAD.pack(len(data)) + data)


def _recv_frame(sock: socket.socket) -> Any:
    """The next value _send_frame() sent; EOFError once the peer has closed."""
    head = sock.recv(_HEAD.size, socket.MSG_WAITALL)
    if len(head) < _HEAD.size:
        raise EOFError("peer closed")
    return pickle.loads(sock.recv(_HEAD.unpack(head)[0], socket.MSG_WAITALL))


def echo(sock: socket.socket) -> None:
    """In the child: answer each value received with None, until the peer closes."""
    with sock:
        while True:
            try:
                _recv_frame(sock)
            except EOFError:
                return
            _send_frame(sock, None)


def _socket_round_trip(count: int, value: bytes) -> float:
    """Seconds per round trip, over *count*: *value* pickled to a child over a
    socket pair, its answer read; the child's end blocking, this one with a
    timeout of DUE: TimeoutError if the child does not answer within it."""
    near, far = socket.socketpair()
    near.settimeout(DUE)  # a child that does not answer: TimeoutError
    with near:
        with far:  # the child holds its own copy once started
            echoing = _context().Process(target=echo, args=(far,))
            echoing.start()
        try:
            _send_frame(near, value)  # the child runs: its start is not measured
            _recv_frame(near)
            began = time.perf_counter()
            for _ in range(count):
                _send_frame(near, value)
                _recv_frame(near)
            return (time.perf_counter() - began) / count
        finally:
            near.close()  # ends echo()
            echoing.join(DUE)
            if echoing.is_alive():  # one that hangs: not left running
                echoing.kill()
                echoing.join()
