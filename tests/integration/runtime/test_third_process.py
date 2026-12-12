# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan made in one process task's child and used in another's, handed over
by the main process."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ChanReply,
    Promise,
    Runtime,
    StoppedError,
    Target,
    Task,
    this_task,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


# -- in the children: module level, so it is imported there -------------------


@dataclass
class Double:
    """A request: twice *n*, and the pid of who answers."""

    reply: ChanReply[tuple[int, int]]
    n: int


def serves(made: Chan[Chan[Double]]) -> None:
    """Hand over a Chan of requests made here, and answer them until it closes."""
    requests: Chan[Double] = Chan(4)
    made.send(requests, timeout=DUE)
    for request in requests:
        request.reply.answer((2 * request.n, os.getpid()))


async def aserves(made: Chan[Chan[Double]]) -> None:
    requests: Chan[Double] = Chan(4)
    await made.asend(requests, timeout=DUE)
    async for request in requests:
        request.reply.answer((2 * request.n, os.getpid()))


def calls(requests: Chan[Double], count: int) -> tuple[list[int], set[int]]:
    """Ask for twice each of *count* numbers, then close; the answers, and the
    pids they came from with this one's."""
    answers = [
        requests.call(lambda reply, n=n: Double(reply, n), timeout=DUE)
        for n in range(count)
    ]
    requests.close()
    return [twice for twice, _ in answers], {pid for _, pid in answers} | {os.getpid()}


def calls_what_it_is_handed(made: Chan[Chan[Double]]) -> tuple[list[int], set[int]]:
    return calls(made.recv(timeout=DUE), 1)


def holds(made: Chan[Chan[int]], end: Chan[None]) -> int:
    """Hand over a Chan made here; once told to, what it holds."""
    chan: Chan[int] = Chan(None)
    made.send(chan, timeout=DUE)
    end.recv(timeout=DUE)
    return len(chan)


def receives(chan: Chan[int], up: Chan[None]) -> str:
    """Receive on *chan*; how that ended."""
    up.send(None, timeout=DUE)
    try:
        return str(chan.recv(timeout=DUE, stop=this_task().stop))
    except StoppedError:
        return "stopped"
    except ChanClosedError:
        return "closed"


def promises(made: Chan[Promise[int]]) -> int:
    """Hand over a Promise made here, and wait for it."""
    promise: Promise[int] = Promise()
    made.send(promise, timeout=DUE)
    return promise.wait(DUE)


def settles(promise: Promise[int]) -> None:
    promise.settle(os.getpid())


# -----------------------------------------------------------------------------


class TestRequests:
    @pytest.mark.parametrize("serve", [serves, aserves], ids=["sync", "async"])
    def test_one_child_answers_another(self, rt: Runtime, serve: object) -> None:
        """The Chan of requests is an argument of the caller's task."""
        made: Chan[Chan[Double]] = Chan(1)
        server = rt.spawn(serve, made, target=Target.ISOLATED)  # type: ignore[arg-type]
        caller = rt.spawn(calls, made.recv(DUE), 20, target=Target.ISOLATED)
        answers, pids = caller.wait(DUE)
        assert answers == [2 * n for n in range(20)]
        assert len(pids) == 2
        server.wait(DUE)  # ended by the caller's close

    def test_it_is_handed_over_in_a_value(self, rt: Runtime) -> None:
        """The main process takes no part: the Chan passes through one of its own."""
        made: Chan[Chan[Double]] = Chan(1)
        rt.spawn(serves, made, target=Target.ISOLATED)
        caller = rt.spawn(calls_what_it_is_handed, made, target=Target.ISOLATED)
        answers, pids = caller.wait(DUE)
        assert (answers, len(pids)) == ([0], 2)


class TestEnds:
    @pytest.fixture
    def held(self, rt: Runtime) -> tuple[Chan[int], Chan[None], Task[int]]:
        """A Chan of a child, what ends that child, and its task."""
        made: Chan[Chan[int]] = Chan(1)
        end: Chan[None] = Chan(1)
        task = rt.spawn(holds, made, end, target=Target.ISOLATED)
        return made.recv(DUE), end, task

    def test_a_receive_stopped_takes_nothing(
        self, rt: Runtime, held: tuple[Chan[int], Chan[None], Task[int]]
    ) -> None:
        chan, end, holder = held
        up: Chan[None] = Chan(1)
        receiver = rt.spawn(receives, chan, up, target=Target.ISOLATED)
        up.recv(DUE)
        assert receiver.cancel().wait(DUE) == "stopped"
        chan.send(7, timeout=DUE)
        end.send(None)
        assert holder.wait(DUE) == 1

    def test_the_end_of_its_home_closes_it(
        self, rt: Runtime, held: tuple[Chan[int], Chan[None], Task[int]]
    ) -> None:
        chan, end, _ = held
        up: Chan[None] = Chan(1)
        receiver = rt.spawn(receives, chan, up, target=Target.ISOLATED)
        up.recv(DUE)
        end.send(None)
        assert receiver.wait(DUE) == "closed"


def test_a_promise_of_one_child_is_settled_in_another(rt: Runtime) -> None:
    made: Chan[Promise[int]] = Chan(1)
    waiter = rt.spawn(promises, made, target=Target.ISOLATED)
    rt.spawn(settles, made.recv(DUE), target=Target.ISOLATED)
    assert waiter.wait(DUE) not in (0, os.getpid())
