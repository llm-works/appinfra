# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Measure what values cost to send to another process, for values of several
kinds and sizes (LOADS), each way a Chan has: by post() and send() to one homed
in the other process, and by recv() there from one homed here. Two baselines on
the same machine stand next to them: a multiprocessing.Queue, and a blocking
ping-pong over a socket pair, the least a round trip between two processes
costs.
"""

from __future__ import annotations

import functools
import os
import pickle
import socket
import statistics
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from multiprocessing.context import ForkServerContext, SpawnContext
from multiprocessing.queues import Queue
from typing import Any, cast

from ..chan import Chan
from ..core.runtime import Runtime, process_context
from ..core.task import Spawner, Target, Task, this_task
from .measure import check_count

# Seconds a child may take to start, or one step of a measurement to end
DUE = 120.0
# Of the Chan send() is measured on: its child takes values faster than they come
CAPACITY = 256
# Rounds a rate is measured in, the median taken: one alone varies by a fifth
ROUNDS = 3
# Bytes sent in one round, about: large values are sent fewer times
ROUND_BYTES = 96 << 20
# Values sent one at a time for the latency, at most
SAMPLES = 100
# Seconds before each of those: the other process waits for it by then
_SETTLE = 0.0005
_HEAD = struct.Struct("!I")


@dataclass(frozen=True)
class Load:
    """What is sent: *value*, time after time, by *tasks* tasks at once, or
    received by as many; it counts as the *holds* values in it."""

    value: Any
    holds: int = 1
    tasks: int = 1


@dataclass(frozen=True)
class Order:
    """A value of a user's class."""

    id: int = 1_000_001
    symbol: str = "MSFT"
    side: str = "buy"
    price: float = 412.5
    size: int = 100
    filled: int = 0
    venue: str = "XNAS"
    account: str = "main"
    tif: str = "day"
    tags: tuple[str, ...] = ("open", "auction")
    note: str | None = None
    live: bool = True


def _dict() -> dict[str, tuple[int, str, float]]:
    """A dict of 12 fields, each a small tuple."""
    return {f"field_{i}": (i, f"value {i}", i * 1.5) for i in range(12)}


# The loads, by what the bench calls them; made as they are measured
LOADS: dict[str, Callable[[], Load]] = {
    "200 B": lambda: Load(os.urandom(200)),
    "200 B, 16 tasks": lambda: Load(os.urandom(200), tasks=16),
    # Each of its own: pickle writes an object it has seen as a reference
    "200 B, lists of 100": lambda: Load(
        [os.urandom(200) for _ in range(100)], holds=100
    ),
    "dict, 12 fields": lambda: Load(_dict()),
    "object, 12 fields": lambda: Load(Order()),
    "64 KiB": lambda: Load(os.urandom(64 << 10)),
    "1 MiB": lambda: Load(os.urandom(1 << 20)),
    "16 MiB": lambda: Load(os.urandom(16 << 20)),
    "64 MiB": lambda: Load(os.urandom(64 << 20)),
}


@dataclass(frozen=True)
class Stream:
    """Values sent one way to another process: how many it took per second,
    the median of ROUNDS rounds; and the median seconds until it has one sent
    alone, None if several tasks send."""

    rate: float
    latency: float | None


@dataclass(frozen=True)
class LinkRates:
    """One load by each way: post() and send() to a Chan homed in the other
    process, recv() there from one homed here, and a multiprocessing.Queue."""

    post: Stream
    send: Stream
    recv: Stream
    queue: Stream


@dataclass(frozen=True)
class _Plan:
    """What both processes know of one stream: its way, the tasks that send or
    receive at once, the values of each in a round, and the samples after."""

    way: str
    tasks: int
    each: int
    samples: int

    @property
    def senders(self) -> int:
        """The tasks that send at once: with recv(), the receivers are many."""
        return 1 if self.way == "recv" else self.tasks

    @property
    def sends(self) -> int:
        """The values sent in a round."""
        return self.tasks * self.each


def link_rates(tasks: Runtime, load: Load, count: int) -> LinkRates:
    """What *load* costs to send from here to a process task's child on
    *tasks*, by each way in turn: some *count* values each, fewer if large."""
    check_count(count)
    size = len(pickle.dumps(load.value, pickle.HIGHEST_PROTOCOL))
    sends = max(2, min(count // ROUNDS, ROUND_BYTES // size))
    each = max(1, sends // load.tasks)
    samples = 0 if load.tasks > 1 else max(4, min(SAMPLES, sends))

    def by(way: str) -> Stream:
        return _stream(tasks, load, _Plan(way, load.tasks, each, samples))

    return LinkRates(by("post"), by("send"), by("recv"), by("queue"))


def take(
    plan: _Plan, source: Any, handover: Chan[Chan[Any]], ended: Chan[float]
) -> list[float]:
    """In the child: say on *ended* that it runs, take each round's values and
    say when the last came, then the samples; returns when each of those came.
    Takes them from *source*, or if None, a Chan homed here and handed over."""
    if source is None:
        source = Chan(CAPACITY if plan.way == "send" else None)
        handover.send(source, timeout=DUE)
    queued = plan.way == "queue"
    get = source.get if queued else functools.partial(source.recv, timeout=DUE)
    ended.send(0.0, timeout=DUE)
    for _ in range(ROUNDS):
        _at_once(this_task(), get, plan.tasks, plan.each)
        ended.send(time.perf_counter(), timeout=DUE)
    came = []
    for _ in range(plan.samples):
        get()
        came.append(time.perf_counter())
        ended.post(0.0)
    return came


def _at_once(on: Spawner, call: Callable[[], Any], tasks: int, each: int) -> None:
    """Make *call* *each* times in each of *tasks* tasks of *on* at once; a
    single one is the caller's own."""

    def calls() -> None:
        for _ in range(each):
            call()

    if tasks == 1:
        calls()
        return
    for task in [on.spawn(calls, target=Target.LOCAL) for _ in range(tasks)]:
        task.wait(timeout=DUE)


def _stream(tasks: Runtime, load: Load, plan: _Plan) -> Stream:
    """*load* sent to a child as *plan* says; on an error the child is killed."""
    source: Any = None  # homed in the child
    if plan.way == "queue":
        source = tasks.process_context.Queue()
    elif plan.way == "recv":
        source = Chan(None)
    handover: Chan[Chan[Any]] = Chan(1)
    ended: Chan[float] = Chan(None)
    taking = tasks.spawn(take, plan, source, handover, ended, target=Target.ISOLATED)
    try:
        ended.recv(timeout=DUE)  # the child runs: its start is not measured
        there = handover.recv(timeout=DUE) if source is None else source
        return _measure(
            tasks, load, plan, _put(plan.way, there, load.value), taking, ended
        )
    except BaseException:
        if isinstance(source, Queue):
            # The values still on their way go nowhere: not waited for at exit
            source.cancel_join_thread()
        taking.kill()
        taking.join(DUE)
        raise


def _put(way: str, there: Any, value: Any) -> Callable[[], Any]:
    """What sends *value* to *there*, a Chan or a Queue, by *way*."""
    if way == "queue":
        return functools.partial(there.put, value)
    if way == "send":
        return functools.partial(there.send, value, DUE)
    return functools.partial(there.post, value)


def _measure(
    tasks: Runtime,
    load: Load,
    plan: _Plan,
    put: Callable[[], Any],
    taking: Task,
    ended: Chan[float],
) -> Stream:
    """The rate and latency of the values *put* sends to the child *taking*."""
    rates = [_rate(tasks, plan, put, ended) for _ in range(ROUNDS)]
    sent = []
    for _ in range(plan.samples):
        time.sleep(_SETTLE)
        sent.append(time.perf_counter())
        put()
        ended.recv(timeout=DUE)
    # On a clock every process of the machine shares
    took = [came - at for came, at in zip(taking.wait(timeout=DUE), sent, strict=True)]
    latency = statistics.median(took) if took else None
    return Stream(statistics.median(rates) * load.holds, latency)


def _rate(
    tasks: Runtime, plan: _Plan, put: Callable[[], Any], ended: Chan[float]
) -> float:
    """One round: the calls of *put* per second, until the child has them all."""
    began = time.perf_counter()
    _at_once(tasks, put, plan.senders, plan.sends // plan.senders)
    return plan.sends / (ended.recv(timeout=DUE) - began)


def _context() -> ForkServerContext | SpawnContext:
    """The context the runtime starts its children in: one whose kind starts
    processes."""
    return cast("ForkServerContext | SpawnContext", process_context())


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


def least_round_trip(count: int, value: bytes) -> float:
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
