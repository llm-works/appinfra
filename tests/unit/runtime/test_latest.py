# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Latest: one value, the newest, read and waited on by any number of readers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from appinfra.runtime import Chan, ChanClosedError, Latest
from appinfra.runtime.chan.waiter import Outcome, ThreadWaiter, Waiter, Waiters

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 5.0


def at_least(level: int) -> Callable[[int], bool]:
    """True of a value of *level* or more."""
    return lambda value: value >= level


class TestLatest:
    def test_set_replaces_the_value(self) -> None:
        latest = Latest(1)
        assert latest.get() == 1
        latest.set(2)
        assert latest.get() == 2

    def test_a_wait_returns_a_value_already_there(self) -> None:
        latest = Latest(0)
        for level in range(1, 100):
            latest.set(level)
        assert latest.wait(at_least(5), DUE) == 99  # the ones before are missed

    def test_a_wait_of_zero_waits_for_nothing(self) -> None:
        latest = Latest(0)
        with pytest.raises(TimeoutError):
            latest.wait(at_least(1), 0)
        assert not latest._waiters  # Private: none left queued

    def test_a_wait_times_out_though_values_keep_coming(self) -> None:
        latest = Latest(0)
        reads: list[int] = []

        def overtaken(value: int) -> bool:
            """Never true, and another value set by the time it returns."""
            reads.append(value)
            latest.set(value + 1)
            return len(reads) == 10  # looping: ends as a failure

        with pytest.raises(TimeoutError):
            latest.wait(overtaken, 0)
        assert reads == [0]

    def test_a_negative_timeout_is_refused(self) -> None:
        with pytest.raises(ValueError, match="timeout"):
            Latest(1).wait(at_least(1), -1)

    def test_a_wait_that_would_block_a_loop_is_refused(self) -> None:
        async def waits() -> None:
            assert Latest(1).wait(at_least(1), DUE) == 1  # there already: no wait
            Latest(0).wait(at_least(1), DUE)

        with pytest.raises(RuntimeError, match="may block the event loop"):
            asyncio.run(waits())

    def test_a_coroutine_awaits_it(self) -> None:
        async def waits() -> int:
            latest = Latest(0)
            asyncio.get_running_loop().call_soon(latest.set, 4)
            return await latest.awaited(at_least(3), DUE)

        assert asyncio.run(waits()) == 4

    def test_a_coroutine_cancelled_leaves_no_waiter(self) -> None:
        async def waits() -> Latest[int]:
            latest = Latest(0)
            waiting = asyncio.ensure_future(latest.awaited(at_least(1)))
            await asyncio.sleep(0)
            assert len(latest._waiters) == 1  # Private
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            return latest

        assert not asyncio.run(waits())._waiters


class TestClosed:
    def test_the_value_stays_readable(self) -> None:
        latest = Latest(3)
        latest.close()
        latest.set(4)  # ignored
        assert latest.is_closed()
        assert latest.get() == 3
        assert latest.wait(at_least(3), DUE) == 3

    def test_a_wait_for_another_value_raises(self) -> None:
        latest = Latest(3)
        latest.close()
        with pytest.raises(ChanClosedError):
            latest.wait(at_least(4), DUE)


class TestFollow:
    def test_it_takes_the_values_already_sent(self) -> None:
        chan: Chan[int] = Chan(None)
        chan.send(1)
        chan.send(2)
        latest = Latest(0)
        latest.follow(chan)
        assert (latest.get(), len(chan)) == (2, 0)

    def test_each_value_sent_sets_it(self) -> None:
        chan: Chan[int] = Chan(0)
        latest = Latest(0)
        latest.follow(chan)
        for level in (1, 2, 3):
            chan.send(level, timeout=0)  # it receives: the send does not wait
            assert latest.get() == level

    def test_the_chans_close_closes_it(self) -> None:
        chan: Chan[int] = Chan(1)
        latest = Latest(0)
        latest.follow(chan)
        chan.send(1)
        chan.close()
        assert (latest.get(), latest.is_closed()) == (1, True)

    def test_a_chan_closed_already_closes_it_after_its_values(self) -> None:
        chan: Chan[int] = Chan(None)
        chan.send(5)
        chan.close()
        latest = Latest(0)
        latest.follow(chan)()  # ended at once: nothing to end
        assert (latest.get(), latest.is_closed()) == (5, True)

    def test_the_close_ends_it_with_a_value_still_out(self) -> None:
        """Private: another receiver, handed the value before the close, leaves
        without it after. The follower has ended at the close; the value is
        back in the Chan for a later receive."""
        chan: Chan[int] = Chan(0)
        waiter = ThreadWaiter()
        with chan._lock:
            chan._state.queue(sending=False).append(waiter)
        latest = Latest(0)
        latest.follow(chan)
        chan.send(7, timeout=0)  # to the receiver that came first
        chan.close()
        assert (latest.get(), latest.is_closed()) == (0, True)
        chan._end_wait(waiter, chan._state.receivers, Outcome.GONE)
        assert chan.recv(timeout=0) == 7

    def test_ended_it_takes_no_more(self) -> None:
        chan: Chan[int] = Chan(1)
        latest = Latest(0)
        end = latest.follow(chan)
        chan.send(1)
        end()
        end()  # again: nothing
        chan.send(2)
        assert (latest.get(), chan.recv(0)) == (1, 2)
        chan.close()
        assert not latest.is_closed()


class Counted(Waiter):
    """Counts its wakes, in place of a thread or a coroutine."""

    def __init__(self, claimed: bool = True) -> None:
        super().__init__()
        self.wakes, self.claimed = 0, claimed

    def claim(self) -> bool:
        return self.claimed

    def wake(self) -> None:
        self.wakes += 1


class TestWaiters:
    def test_first_pops_in_order_and_skips_one_not_to_settle(self) -> None:
        taken, a, b = Counted(claimed=False), Counted(), Counted()
        waiters = Waiters([taken, a, b])
        assert [waiters.first() for _ in range(3)] == [a, b, None]

    def test_settle_all_settles_every_one_and_leaves_none(self) -> None:
        a, b = Counted(), Counted()
        waiters = Waiters([a, b])
        waiters.settle_all(Outcome.CLOSED)
        assert [w.outcome for w in (a, b)] == [Outcome.CLOSED] * 2
        assert (a.wakes, b.wakes, len(waiters)) == (1, 1, 0)

    def test_leave_removes_one_still_waiting_only(self) -> None:
        a, b = Counted(), Counted()
        waiters = Waiters([a, b])
        waiters.leave(a, Outcome.TIMEOUT)
        waiters.leave(a, Outcome.GONE)  # settled: nothing more
        assert (a.outcome, a.wakes, list(waiters)) == (Outcome.TIMEOUT, 1, [b])
