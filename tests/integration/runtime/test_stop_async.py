# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""StopToken.stopped(): the token's wait for a coroutine, on an event loop."""

from __future__ import annotations

import asyncio
import threading

import pytest

from appinfra.runtime import StopToken

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


def callbacks(token: StopToken) -> int:
    """Private: how many callbacks *token* holds, one per wait still waiting."""
    held = token._callbacks
    return 0 if held is None else len(held[1])


async def waiting_on(token: StopToken, timeout: float | None = None) -> asyncio.Task:
    """A stopped() on *token*, begun: it waits by the time this returns."""
    waiting = asyncio.ensure_future(token.stopped(timeout))
    await asyncio.sleep(0)  # runs it up to its wait
    assert callbacks(token) == 1
    return waiting


class TestStopped:
    @pytest.mark.asyncio
    async def test_a_running_token_answers_false_at_once(self) -> None:
        """A timeout of 0 is is_set(): nothing is waited for or registered."""
        token = StopToken()
        assert await token.stopped(0) is False
        assert callbacks(token) == 0

    @pytest.mark.asyncio
    async def test_a_stopped_token_answers_true_whatever_the_timeout(self) -> None:
        token = StopToken()
        token.stop()
        assert await token.stopped(0) is True
        assert await token.stopped() is True
        assert await token.stopped(DUE) is True

    @pytest.mark.asyncio
    async def test_a_stop_on_the_loop_ends_the_wait(self) -> None:
        token = StopToken()
        waiting = await waiting_on(token)
        token.stop()
        assert await asyncio.wait_for(waiting, DUE) is True

    @pytest.mark.asyncio
    async def test_a_stop_from_another_thread_ends_the_wait(self) -> None:
        """stop() calls the wait's callback on its own thread: the wait is
        resumed on its loop from there."""
        token = StopToken()
        waiting = await waiting_on(token, DUE)
        stopper = threading.Thread(target=token.stop)
        stopper.start()
        assert await asyncio.wait_for(waiting, DUE) is True
        stopper.join(DUE)

    @pytest.mark.asyncio
    async def test_a_stop_of_its_parent_ends_the_wait(self) -> None:
        parent = StopToken()
        token = parent.child()
        waiting = await waiting_on(token)
        parent.stop()
        assert await asyncio.wait_for(waiting, DUE) is True

    @pytest.mark.asyncio
    async def test_two_waits_both_end(self) -> None:
        token = StopToken()
        both = asyncio.gather(token.stopped(), token.stopped(DUE))
        await asyncio.sleep(0)  # both are waiting by now
        assert callbacks(token) == 2
        token.stop()
        assert await asyncio.wait_for(both, DUE) == [True, True]

    @pytest.mark.asyncio
    async def test_the_time_running_out_answers_false_and_leaves_no_callback(
        self,
    ) -> None:
        """The time running out is what is under test: nothing stops the
        token, so however late the timer fires, the answer holds."""
        token = StopToken()
        assert await token.stopped(0.01) is False
        assert not token.is_set()
        assert callbacks(token) == 0

    @pytest.mark.asyncio
    async def test_a_cancelled_wait_leaves_no_callback(self) -> None:
        token = StopToken()
        waiting = await waiting_on(token)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert callbacks(token) == 0
        assert not token.is_set()
