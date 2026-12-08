# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""StopSignal.stopped(): the signal's wait for a coroutine, on an event loop."""

from __future__ import annotations

import asyncio
import threading

import pytest

from appinfra.runtime import StopSignal
from tests.helpers.loop_clock import hold_clock, settled

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


def callbacks(signal: StopSignal) -> int:
    """Private: how many waits *signal*'s Latest holds, each still waiting."""
    latest = signal._latest
    return 0 if latest is None else len(latest._waiters)


async def waiting_on(signal: StopSignal, timeout: float | None = None) -> asyncio.Task:
    """A stopped() on *signal*, begun: it waits by the time this returns."""
    waiting = asyncio.ensure_future(signal.stopped(timeout))
    await asyncio.sleep(0)  # runs it up to its wait
    assert callbacks(signal) == 1
    return waiting


class TestStopped:
    @pytest.mark.asyncio
    async def test_a_running_signal_answers_false_at_once(self) -> None:
        """A timeout of 0 is is_set(): nothing is waited for or registered."""
        signal = StopSignal()
        assert await signal.stopped(0) is False
        assert callbacks(signal) == 0

    @pytest.mark.asyncio
    async def test_a_stopped_signal_answers_true_whatever_the_timeout(self) -> None:
        signal = StopSignal()
        signal.set()
        assert await signal.stopped(0) is True
        assert await signal.stopped() is True
        assert await signal.stopped(DUE) is True

    @pytest.mark.asyncio
    async def test_a_stop_on_the_loop_ends_the_wait(self) -> None:
        signal = StopSignal()
        waiting = await waiting_on(signal)
        signal.set()
        assert await asyncio.wait_for(waiting, DUE) is True

    @pytest.mark.asyncio
    async def test_a_stop_from_another_thread_ends_the_wait(self) -> None:
        """stop() wakes the wait on its own thread: the wait is resumed on its
        loop from there."""
        signal = StopSignal()
        waiting = await waiting_on(signal, DUE)
        stopper = threading.Thread(target=signal.set)
        stopper.start()
        assert await asyncio.wait_for(waiting, DUE) is True
        stopper.join(DUE)

    @pytest.mark.asyncio
    async def test_two_waits_both_end(self) -> None:
        signal = StopSignal()
        both = asyncio.gather(signal.stopped(), signal.stopped(DUE))
        await asyncio.sleep(0)  # both are waiting by now
        assert callbacks(signal) == 2
        signal.set()
        assert await asyncio.wait_for(both, DUE) == [True, True]

    @pytest.mark.asyncio
    async def test_the_time_running_out_answers_false_and_leaves_no_callback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        advance = hold_clock(monkeypatch)
        signal = StopSignal()
        waiting = await waiting_on(signal, 1.0)
        advance(1.0)
        assert await settled(waiting) is False
        assert not signal.is_set()
        assert callbacks(signal) == 0

    @pytest.mark.asyncio
    async def test_a_stop_as_the_time_runs_out_answers_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stop and the wait's timer come due in one pass of the loop,
        the stop first: the wait answers for the signal as it stands."""
        advance = hold_clock(monkeypatch)
        signal = StopSignal()
        # Due before the wait's timer, and in the same pass: one advance
        # passes both deadlines
        asyncio.get_running_loop().call_later(0.5, signal.set)
        waiting = await waiting_on(signal, 1.0)
        advance(1.0)
        assert await settled(waiting) is True

    @pytest.mark.asyncio
    async def test_a_cancelled_wait_leaves_no_callback(self) -> None:
        signal = StopSignal()
        waiting = await waiting_on(signal)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert callbacks(signal) == 0
        assert not signal.is_set()
