# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""ChanReply: one answer to one request. The caller waits on it; the answer,
given once, never waits, also from another process."""

from __future__ import annotations

import asyncio
import copy
import functools
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ChanReply,
    Runtime,
    StoppedError,
    Target,
    this_task,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


async def answer_on_the_loop(reply: ChanReply[Any], value: Any) -> None:
    """Answer from a task on an event loop, where nothing may wait."""
    reply.answer(value)


async def fail_on_the_loop(reply: ChanReply[Any]) -> None:
    reply.fail(KeyError("missing"))


async def answer_unpicklable(reply: ChanReply[Any]) -> None:
    """Answer with a lock, which does not pickle."""
    reply.answer(threading.Lock())


class CodedError(Exception):
    """Pickles, but does not unpickle: its pickle calls it with the message alone."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


async def fail_with_a_coded_error(reply: ChanReply[Any]) -> None:
    reply.fail(CodedError(7, "coded"))


def _rebuilt_in(pid: int) -> OnlyHere:
    """Unpickle an OnlyHere: in the process it was made in, and nowhere else."""
    if os.getpid() != pid:
        raise ValueError(f"made in process {pid}, not here")
    return OnlyHere(pid)


class OnlyHere:
    """A value that pickles anywhere and unpickles only where it was made."""

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuilt_in, (self.pid,))


class RaisesOnPickle:
    """A value whose pickling raises *error*: user code, raising anything."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def __reduce__(self) -> tuple[Any, ...]:
        raise self.error


async def answer_unpicklable_with(reply: ChanReply[Any], error: BaseException) -> None:
    reply.answer(RaisesOnPickle(error))


async def answer_with_a_value_from_here(reply: ChanReply[Any]) -> None:
    reply.answer(OnlyHere(os.getpid()))


class ChanError(Exception):
    """An error that carries a Chan, as the link carries one."""

    def __init__(self, chan: Chan[int]) -> None:
        super().__init__(chan)
        self.chan = chan


async def fail_with_a_chan(reply: ChanReply[Any], chan: Chan[int]) -> None:
    reply.fail(ChanError(chan))


def _until_receiving(reply: ChanReply[Any], n: int) -> None:
    """Return once *n* waits are blocked on *reply*: nothing signals that, so
    poll, the deadline the failure path."""
    deadline = time.monotonic() + DUE
    while len(reply._chan._state.receivers) < n:  # Private: the waits blocked
        assert time.monotonic() < deadline, "the waits never blocked"
        time.sleep(0.001)


async def _awaited(reply: ChanReply[int]) -> int:
    return await reply


@dataclass(frozen=True)
class Double:
    """A request: answered with 2 * *n*, or failed for a negative one."""

    n: int
    reply: ChanReply[int]


def serve(requests: Chan[Double], count: int) -> None:
    """Handle *count* requests."""
    for _ in range(count):
        request = requests.recv()
        if request.n < 0:
            request.reply.fail(ValueError(f"negative: {request.n}"))
        else:
            request.reply.answer(2 * request.n)


def call_from_a_child(requests: Chan[Double], n: int) -> int:
    """call() on a proxy, from a process task: its reply homed in the child."""
    return requests.call(functools.partial(Double, n), timeout=DUE)


async def acall_from_a_child(requests: Chan[Double], n: int) -> int:
    """acall() on a proxy, from a process task's event loop."""
    return await requests.acall(functools.partial(Double, n), timeout=DUE)


class TestCall:
    def test_call_gives_the_answer(self, rt: Runtime) -> None:
        requests: Chan[Double] = Chan(None)
        rt.spawn(serve, requests, 1)
        assert requests.call(functools.partial(Double, 21), timeout=DUE) == 42

    def test_call_raises_the_error_failed_with(self, rt: Runtime) -> None:
        requests: Chan[Double] = Chan(None)
        rt.spawn(serve, requests, 1)
        with pytest.raises(ValueError, match="negative: -1"):
            requests.call(lambda r: Double(-1, r), timeout=DUE)

    def test_the_timeout_bounds_the_send(self) -> None:
        """Nothing receives on an unbuffered Chan: the send times out."""
        requests: Chan[Double] = Chan(0)
        with pytest.raises(TimeoutError):
            requests.call(functools.partial(Double, 1), timeout=0)

    def test_the_timeout_bounds_the_wait(self) -> None:
        """Sent, never answered: the wait times out."""
        requests: Chan[Double] = Chan(None)
        with pytest.raises(TimeoutError):
            requests.call(functools.partial(Double, 1), timeout=0)
        assert len(requests) == 1

    def test_a_closed_channel_refuses_the_call(self) -> None:
        requests: Chan[Double] = Chan(None)
        requests.close()
        with pytest.raises(ChanClosedError):
            requests.call(functools.partial(Double, 1))

    def test_acall_on_the_loop(self, rt: Runtime) -> None:
        requests: Chan[Double] = Chan(None)
        rt.spawn(serve, requests, 1)

        async def caller() -> int:
            return await requests.acall(functools.partial(Double, 4), timeout=DUE)

        assert rt.spawn(caller).wait(DUE) == 8

    def test_call_on_the_loop_is_refused_before_it_sends(self, rt: Runtime) -> None:
        """Refused as send() and recv() are, naming acall(); nothing is sent."""
        requests: Chan[Double] = Chan(None)

        async def caller() -> int:
            return requests.call(functools.partial(Double, 1), timeout=DUE)

        with pytest.raises(RuntimeError, match=r"call\(\) .* await acall\(\)"):
            rt.spawn(caller).wait(DUE)
        assert len(requests) == 0

    @pytest.mark.parametrize("caller", [call_from_a_child, acall_from_a_child])
    def test_a_process_task_calls_a_server_here(self, rt: Runtime, caller: Any) -> None:
        """The request crosses out, the answer is posted back to the child."""
        requests: Chan[Double] = Chan(None)
        rt.spawn(serve, requests, 1)
        child = rt.spawn(caller, requests, 5, target=Target.ISOLATED)
        assert child.wait(DUE) == 10


class TestAnswer:
    def test_wait_gives_the_answer(self, rt: Runtime) -> None:
        reply: ChanReply[int] = ChanReply()
        rt.spawn(reply.answer, 42)
        assert reply.wait(DUE) == 42

    def test_wait_raises_the_error_failed_with(self, rt: Runtime) -> None:
        reply: ChanReply[int] = ChanReply()
        rt.spawn(reply.fail, KeyError("missing"))
        with pytest.raises(KeyError, match="missing"):
            reply.wait(DUE)

    def test_a_second_answer_is_refused(self) -> None:
        reply: ChanReply[int] = ChanReply()
        reply.answer(1)
        with pytest.raises(RuntimeError, match="answer already"):
            reply.fail(ValueError())
        assert reply.wait(0) == 1

    def test_an_answer_from_another_copy_once_answered_is_dropped(self) -> None:
        """A copy, as a crossing makes one, answers anew: once the caller has
        its answer, nothing is left to take it, and it is dropped."""
        reply: ChanReply[int] = ChanReply()
        other = copy.copy(reply)
        reply.answer(1)
        assert reply.wait(0) == 1
        other.answer(2)
        assert len(reply._chan) == 0  # Private: nothing buffered, unread
        assert reply.wait(0) == 1

    def test_a_later_wait_gives_the_same_answer(self) -> None:
        reply: ChanReply[int] = ChanReply()
        reply.fail(KeyError("missing"))
        for _ in range(2):
            with pytest.raises(KeyError):
                reply.wait(0)

    def test_a_wait_that_times_out_leaves_the_answer_to_come(self) -> None:
        reply: ChanReply[int] = ChanReply()
        with pytest.raises(TimeoutError):
            reply.wait(0)
        reply.answer(7)
        assert reply.wait(0) == 7

    def test_answered_on_the_loop_and_awaited(self, rt: Runtime) -> None:
        """answer() on the loop never waits; ``await reply`` there too."""
        reply: ChanReply[str] = ChanReply()

        async def caller() -> str:
            rt.spawn(answer_on_the_loop, reply, "up")
            return await reply

        assert rt.spawn(caller).wait(DUE) == "up"

    def test_wait_on_the_loop_is_refused(self, rt: Runtime) -> None:
        """Refused as recv() is, naming ``await reply``; timeout=0 answers."""
        reply: ChanReply[int] = ChanReply()

        async def caller() -> int:
            with pytest.raises(TimeoutError):
                reply.wait(0)
            return reply.wait(DUE)

        with pytest.raises(RuntimeError, match=r"wait\(\) .* await the reply"):
            rt.spawn(caller).wait(DUE)

    def test_wait_on_the_loop_takes_an_answer_already_there(self, rt: Runtime) -> None:
        """Nothing to wait for: an answer given, never taken, is returned."""
        reply: ChanReply[int] = ChanReply()

        async def caller() -> int:
            reply.answer(7)
            return reply.wait()

        assert rt.spawn(caller).wait(DUE) == 7

    def test_waits_at_once_each_get_the_answer(self) -> None:
        """The first to take the answer closes the reply's Chan; the other,
        woken by that close, gives the same answer, not ClosedError."""
        reply: ChanReply[int] = ChanReply()
        got: list[object] = []

        def waiter() -> None:
            try:
                got.append(reply.wait(DUE))
            except Exception as e:
                got.append(e)

        threads = [threading.Thread(target=waiter) for _ in range(2)]
        for thread in threads:
            thread.start()
        _until_receiving(reply, 2)
        reply.answer(7)
        for thread in threads:
            thread.join(DUE)
        assert got == [7, 7]

    def test_awaits_at_once_each_get_the_answer(self, rt: Runtime) -> None:
        reply: ChanReply[int] = ChanReply()

        async def caller() -> list[int]:
            waits = [asyncio.ensure_future(_awaited(reply)) for _ in range(2)]
            while len(reply._chan._state.receivers) < 2:  # Private: both are waiting
                await asyncio.sleep(0)
            reply.answer(7)
            return list(await asyncio.gather(*waits))

        assert rt.spawn(caller).wait(DUE) == [7, 7]

    def test_a_stop_ends_the_wait(self, rt: Runtime) -> None:
        reply: ChanReply[int] = ChanReply()
        waiting = threading.Event()

        def caller() -> int:
            waiting.set()
            return reply.wait(DUE, stop=this_task().stop)

        task = rt.spawn(caller)
        assert waiting.wait(DUE)
        task.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)


class TestAcrossProcesses:
    def test_answered_from_a_process_tasks_loop(self, rt: Runtime) -> None:
        """The answer crosses back without the child's loop waiting on it: a
        waiting send on a proxy is refused there."""
        reply: ChanReply[dict[str, int]] = ChanReply()
        rt.spawn(answer_on_the_loop, reply, {"n": 1}, target=Target.ISOLATED)
        assert reply.wait(DUE) == {"n": 1}

    def test_failed_from_a_process_task(self, rt: Runtime) -> None:
        reply: ChanReply[int] = ChanReply()
        rt.spawn(fail_on_the_loop, reply, target=Target.ISOLATED)
        with pytest.raises(KeyError, match="missing"):
            reply.wait(DUE)

    def test_an_answer_that_cannot_cross_fails_the_wait(self, rt: Runtime) -> None:
        """An unpicklable answer reaches the caller as a RuntimeError naming why."""
        reply: ChanReply[Any] = ChanReply()
        rt.spawn(answer_unpicklable, reply, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match="could not be sent"):
            reply.wait(DUE)

    @pytest.mark.parametrize(
        "error",
        [TimeoutError("pickling timed out"), ChanClosedError("pickling closed")],
    )
    def test_a_pickling_error_named_as_a_channel_outcome_fails_the_wait(
        self, rt: Runtime, error: BaseException
    ) -> None:
        """Pickling raising TimeoutError or ClosedError is still a pickling
        failure, not a full or closed reply."""
        reply: ChanReply[Any] = ChanReply()
        rt.spawn(answer_unpicklable_with, reply, error, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match="could not be sent.*pickling"):
            reply.wait(DUE)

    def test_an_error_that_cannot_be_rebuilt_fails_the_wait(self, rt: Runtime) -> None:
        """One that pickles but does not unpickle here: a RuntimeError naming why."""
        reply: ChanReply[int] = ChanReply()
        rt.spawn(fail_with_a_coded_error, reply, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match="could not be sent"):
            reply.wait(DUE)

    def test_a_value_that_cannot_be_rebuilt_fails_the_wait(self, rt: Runtime) -> None:
        """Pickled in the answerer's process, not unpickled in the caller's: a
        RuntimeError naming why, not a wait that never ends."""
        reply: ChanReply[Any] = ChanReply()
        rt.spawn(answer_with_a_value_from_here, reply, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match="could not be sent.*not here"):
            reply.wait(DUE)

    def test_an_error_carrying_a_chan_crosses(self, rt: Runtime) -> None:
        """The link carries a Chan inside an error, as inside a value."""
        reply: ChanReply[int] = ChanReply()
        chan: Chan[int] = Chan(1)
        rt.spawn(fail_with_a_chan, reply, chan, target=Target.ISOLATED)
        with pytest.raises(ChanError) as caught:
            reply.wait(DUE)
        assert caught.value.chan is chan

    def test_a_local_error_is_kept_as_is(self) -> None:
        """Answered in its own process, an error never crosses: no round trip."""
        reply: ChanReply[int] = ChanReply()
        reply.fail(CodedError(7, "coded"))
        with pytest.raises(CodedError) as caught:
            reply.wait(0)
        assert caught.value.code == 7


def test_asyncio_wait_for_bounds_an_await(rt: Runtime) -> None:
    reply: ChanReply[int] = ChanReply()

    async def caller() -> None:
        await asyncio.wait_for(reply, 0)

    with pytest.raises(TimeoutError):
        rt.spawn(caller).wait(DUE)
