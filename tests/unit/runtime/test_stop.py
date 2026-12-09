# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for StopSignal."""

import asyncio
import pickle
from collections.abc import Callable
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    ChanRecv,
    ChanReply,
    Correlator,
    Latest,
    Promise,
    StoppedError,
    StopSignal,
    aselect,
    select,
)
from appinfra.runtime.chan.waiter import Outcome, Waiter


class Woken(Waiter):
    """Counts its wakes, in place of a thread or a coroutine."""

    def __init__(self) -> None:
        super().__init__()
        self.wakes = 0

    def wake(self) -> None:
        self.wakes += 1


class TestStopSignal:
    def test_a_new_signal_is_not_stopped(self):
        signal = StopSignal()
        assert not signal.is_set()
        assert not signal.wait(timeout=0)

    def test_stop_sets_it_for_good(self):
        signal = StopSignal()
        signal.set()
        signal.set()  # idempotent
        assert signal.is_set()
        assert signal.wait(timeout=0)

    def test_a_wait_of_no_time_or_less_answers_at_once(self):
        signal = StopSignal()
        assert not signal.wait(timeout=-1.0)

    def test_a_signal_only_checked_or_set_makes_no_latest(self):
        signal = StopSignal()
        signal.is_set()
        signal.wait(timeout=0)
        signal.set()
        assert signal._latest is None  # Private: what its waits wait on

    def test_it_does_not_pickle(self):
        """A copy in another process would be a signal nothing stops."""
        with pytest.raises(TypeError, match="does not cross to another process"):
            pickle.dumps(StopSignal())


class TestWakes:
    """What a wait given stop= has the signal do: wake it, and no more."""

    def test_stop_wakes_it_once_and_leaves_its_outcome(self):
        signal, waiter = StopSignal(), Woken()
        signal._wakes(waiter)
        signal.set()
        signal.set()
        assert waiter.wakes == 1
        assert waiter.outcome is Outcome.PENDING  # its own wait's to settle

    def test_on_a_stopped_signal_it_is_woken_at_once(self):
        signal, waiter = StopSignal(), Woken()
        signal.set()
        signal._wakes(waiter)
        assert waiter.wakes == 1

    def test_one_that_was_ended_is_not_woken_and_not_kept(self):
        signal, waiter = StopSignal(), Woken()
        end = signal._wakes(waiter)
        end()
        end()  # twice is harmless
        assert signal._latest is not None  # Private: made by the first wait
        assert not signal._latest._waiters  # nothing kept
        signal.set()
        assert waiter.wakes == 0

    def test_each_of_several_is_woken(self):
        signal, waiters = StopSignal(), [Woken() for _ in range(3)]
        for waiter in waiters:
            signal._wakes(waiter)
        signal.set()
        assert [waiter.wakes for waiter in waiters] == [1, 1, 1]


# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 5.0


def correlator() -> Correlator[int]:
    """A Correlator on a transport that takes each message and brings none."""
    return Correlator(
        lambda message, timeout: None,
        key=lambda message: message,
        failed=lambda message: False,
        final=lambda message: True,
    )


# Every wait that takes a stop, each on something that never comes
WAITS: dict[str, Callable[[StopSignal], Any]] = {
    "send": lambda stop: Chan[int](0).send(1, DUE, stop=stop),
    "recv": lambda stop: Chan[int](0).recv(DUE, stop=stop),
    "call": lambda stop: Chan[Any](None).call(lambda reply: reply, DUE, stop=stop),
    "select": lambda stop: select(ChanRecv(Chan[int](0)), timeout=DUE, stop=stop),
    "promise": lambda stop: Promise[int]().wait(DUE, stop=stop),
    "reply": lambda stop: ChanReply[int]().wait(DUE, stop=stop),
    "latest": lambda stop: Latest(0).wait(bool, DUE, stop=stop),
    "correlator submit": lambda stop: correlator().submit(1, DUE, stop=stop),
    "correlator stream": lambda stop: next(correlator().stream(1, DUE, stop=stop)),
    "correlator recv": lambda stop: correlator().recv(DUE, stop=stop),
}
ASYNC_WAITS: dict[str, Callable[[StopSignal], Any]] = {
    "asend": lambda stop: Chan[int](0).asend(1, stop=stop),
    "arecv": lambda stop: Chan[int](0).arecv(stop=stop),
    "acall": lambda stop: Chan[Any](None).acall(lambda reply: reply, stop=stop),
    "aselect": lambda stop: aselect(ChanRecv(Chan[int](0)), stop=stop),
    "awaited": lambda stop: Latest(0).awaited(bool, stop=stop),
}


class TestWaits:
    @pytest.mark.parametrize("wait", WAITS.values(), ids=WAITS)
    def test_a_signal_already_set_ends_it(self, wait: Callable[[StopSignal], Any]):
        signal = StopSignal()
        signal.set()
        with pytest.raises(StoppedError, match="stopped while waiting"):
            wait(signal)

    @pytest.mark.parametrize("wait", ASYNC_WAITS.values(), ids=ASYNC_WAITS)
    def test_a_signal_set_meanwhile_ends_it(self, wait: Callable[[StopSignal], Any]):
        async def stopped_while_waiting() -> None:
            signal = StopSignal()
            waiting = asyncio.ensure_future(wait(signal))
            await asyncio.sleep(0)  # runs it up to its wait
            assert signal._latest is not None and signal._latest._waiters  # Private
            signal.set()
            with pytest.raises(StoppedError, match="stopped while waiting"):
                await asyncio.wait_for(waiting, DUE)

        asyncio.run(stopped_while_waiting())

    def test_a_value_there_comes_before_a_signal_set(self):
        signal, chan = StopSignal(), Chan[int](1)
        signal.set()
        chan.send(7, stop=signal)
        assert chan.recv(stop=signal) == 7
