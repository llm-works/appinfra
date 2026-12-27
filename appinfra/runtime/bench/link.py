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
from typing import Any, Literal, cast

from ..chan import Chan, ClosedError
from ..core.runtime import Runtime, process_context
from ..core.task import Spawner, Target, Task, TaskDone, this_task
from .measure import cancel_all, check_count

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
# How a value gets to the other process: the fields of LinkRates
Way = Literal["post", "send", "recv", "queue"]


@dataclass(frozen=True)
class Load:
    """What is sent: *value*, time after time, by *tasks* tasks at once, or
    received by as many; it counts as the *holds* values in it."""

    value: Any
    holds: int = 1
    tasks: int = 1

    def __post_init__(self) -> None:
        """Refuse a load that sends nothing."""
        if self.holds < 1 or self.tasks < 1:
            got = f"{self.holds} and {self.tasks}"
            raise ValueError(f"holds and tasks must be at least 1, got {got}")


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

    way: Way
    tasks: int
    each: int
    samples: int

    @property
    def senders(self) -> int:
        """The tasks that send at once: many, but with recv()."""
        return 1 if self.way == "recv" else self.tasks

    @property
    def receivers(self) -> int:
        """The tasks that receive at once: many only with recv()."""
        return self.tasks if self.way == "recv" else 1

    @property
    def sends(self) -> int:
        """The values sent in a round."""
        return self.tasks * self.each


def link_rates(rt: Runtime, load: Load, count: int) -> LinkRates:
    """What *load* costs to send from here to a process task's child on *rt*,
    by each way in turn. Its value is sent some *count* times, fewer if large,
    but at least once by each of its tasks in each round."""
    check_count(count)
    size = len(pickle.dumps(load.value, pickle.HIGHEST_PROTOCOL))
    sends = max(2, min(count // ROUNDS, ROUND_BYTES // size))
    each = max(1, sends // load.tasks)
    samples = 0 if load.tasks > 1 else max(4, min(SAMPLES, sends))

    def by(way: Way) -> Stream:
        return _stream(rt, load, _Plan(way, load.tasks, each, samples))

    # send() first: it raises why the child cannot unpickle a value, post() never
    return LinkRates(
        send=by("send"), post=by("post"), recv=by("recv"), queue=by("queue")
    )


def take(
    plan: _Plan, source: Any, handover: Chan[Chan[Any]], reached: Chan[float]
) -> None:
    """In the child: take each round's values, then the samples, from *source*,
    or if None, from a Chan homed here and handed over. *reached* gets the
    perf_counter() at which it runs, has each round's last value, and has each
    sample, in this order."""
    if source is None:
        source = Chan(CAPACITY if plan.way == "send" else None)
        handover.send(source, timeout=DUE)
    queued = plan.way == "queue"
    # No timeout for the queue: get() then polls first, and the rate at 200 B
    # reads over a third lower
    get = source.get if queued else functools.partial(source.recv, timeout=DUE)
    reached.send(time.perf_counter(), timeout=DUE)
    for _ in range(ROUNDS):
        _at_once(this_task(), get, plan.receivers, plan.sends // plan.receivers)
        reached.send(time.perf_counter(), timeout=DUE)
    for _ in range(plan.samples):
        get()
        reached.post(time.perf_counter())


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


def _stream(rt: Runtime, load: Load, plan: _Plan) -> Stream:
    """*load* sent to a child as *plan* says; on an error the child is killed,
    and its own error, if it had one, is raised."""
    source: Any = None  # homed in the child
    if plan.way == "queue":
        source = rt.process_context.Queue()
    elif plan.way == "recv":
        source = Chan(None)
    handover: Chan[Chan[Any]] = Chan(1)
    reached: Chan[Any] = Chan(None)  # take()'s times, and how the child ended
    taking = rt.spawn(
        take, plan, source, handover, reached, done=reached, target=Target.ISOLATED
    )
    try:
        _next(reached)  # the child runs: its start is not measured
        there = handover.recv(timeout=DUE) if source is None else source
        put = _put(plan.way, there, load.value)
        return _measure(rt, load, plan, put, taking, reached)
    except BaseException as e:
        if isinstance(source, Queue):
            # The values still on their way go nowhere: not waited for at exit
            source.cancel_join_thread()
        if isinstance(e, ClosedError):
            # The child is ending: killed now, it would count as stopped
            taking.join(DUE)
        taking.kill()
        cancel_all([taking])
        raise


def _next(reached: Chan[Any]) -> float:
    """The next time from the child, on a clock every process of the machine
    shares; if the child ended instead, its error is raised."""
    at = reached.recv(timeout=DUE)
    if isinstance(at, TaskDone):
        raise at.error or RuntimeError("the child ended early")
    return float(at)


def _put(way: Way, there: Any, value: Any) -> Callable[[], Any]:
    """What sends *value* to *there*, a Chan or a Queue, by *way*."""
    match way:
        case "queue":
            return functools.partial(there.put, value)
        case "send":
            return functools.partial(there.send, value, DUE)
        case "post" | "recv":
            return functools.partial(there.post, value)


def _measure(
    rt: Runtime,
    load: Load,
    plan: _Plan,
    put: Callable[[], Any],
    taking: Task,
    reached: Chan[Any],
) -> Stream:
    """The rate and latency of the values *put* sends to the child *taking*."""
    rates = [_rate(rt, plan, put, reached) for _ in range(ROUNDS)]
    took = []
    for _ in range(plan.samples):
        time.sleep(_SETTLE)
        sent = time.perf_counter()
        put()
        took.append(_next(reached) - sent)
    taking.wait(timeout=DUE)
    latency = statistics.median(took) if took else None
    return Stream(statistics.median(rates) * load.holds, latency)


def _rate(
    rt: Runtime, plan: _Plan, put: Callable[[], Any], reached: Chan[Any]
) -> float:
    """One round: the calls of *put* per second, until the child has them all."""
    began = time.perf_counter()
    _at_once(rt, put, plan.senders, plan.sends // plan.senders)
    return plan.sends / (_next(reached) - began)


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
