# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Tests for rate limiting functionality.

Tests key rate limiter features including:
- Rate limiter initialization
- Rate limiting behavior
- Waiting between operations
- Exponential backoff
"""

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Iterator
from unittest.mock import Mock, patch

import pytest

import appinfra.rate_limit
from appinfra.rate_limit import Backoff, RateLimiter
from appinfra.runtime import StopSignal
from appinfra.stop import StopEvent, StoppedError

# Seconds a wait that is to end early may take: the failure path, never waited out
LONG = 60.0


@pytest.fixture
def clock(fake_clock):
    """Put this module's sleeps on the fake clock with the limiter's, so they take no real time.

    Every assertion holds on the real clock as well. Calls are bracketed by clock readings
    taken just before and after them, which bound the time the limiter read; on the fake
    clock the two readings are equal and the bounds exact. A "not yet" checked right after
    claiming a slot holds unless the machine stalls for a whole interval in between.
    """
    fake_clock.patch(__name__)


def _paced_calls(per_minute: float, calls: int, **kwargs) -> list[float]:
    """Make a RateLimiter, call next() ``calls`` times, and check each call against its slot.

    The k-th slot is at least k intervals after the limiter was made, so the k-th call
    returns no earlier; it sleeps the wait it returns; and it waits no longer than from its
    start to the latest its slot can be, one interval after the previous call returned (or
    after the limiter was made). On the fake clock these meet at one interval per call.
    """
    interval = 60.0 / per_minute
    created = time.monotonic()
    limiter = RateLimiter(Mock(), per_minute=per_minute, **kwargs)
    latest = time.monotonic()
    waits = []
    for k in range(1, calls + 1):
        before = time.monotonic()
        wait = limiter.next()
        after = time.monotonic()
        assert after >= created + k * interval, f"call {k} returned before its slot"
        assert after - before >= wait, f"call {k} did not sleep its wait"
        assert wait <= latest + interval - before, f"call {k} waited past its slot"
        latest = after
        waits.append(wait)
    return waits


# =============================================================================
# Test RateLimiter Initialization
# =============================================================================


class TestRateLimiterInitialization:
    """Test RateLimiter initialization."""

    def test_init_with_per_minute(self):
        """Test initialization with per_minute parameter."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)
        assert limiter.per_minute == 60
        assert isinstance(limiter.last_t, float)

    def test_init_initial_true_slot_available(self):
        """Test initial=True makes first slot immediately available."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)
        # last_t should be <= now, so first call goes through
        assert limiter.last_t <= time.monotonic()

    def test_init_initial_false_slot_delayed(self):
        """Test initial=False delays first slot by one interval."""
        mock_logger = Mock()
        now = time.monotonic()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=False)
        # last_t should be ~1s in the future (60/60 = 1s)
        assert limiter.last_t > now

    def test_init_with_logger(self):
        """Test initialization with logger."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)
        assert limiter._lg is mock_logger

    def test_init_with_zero_per_minute_raises(self):
        """Test initialization with zero per_minute raises ValueError."""
        mock_logger = Mock()
        with pytest.raises(ValueError, match="per_minute must be positive"):
            RateLimiter(mock_logger, per_minute=0)

    def test_init_with_negative_per_minute_raises(self):
        """Test initialization with negative per_minute raises ValueError."""
        mock_logger = Mock()
        with pytest.raises(ValueError, match="per_minute must be positive"):
            RateLimiter(mock_logger, per_minute=-10)


# =============================================================================
# Test RateLimiter next() Method
# =============================================================================


class TestRateLimiterNext:
    """Test RateLimiter next() method."""

    def test_first_call_waits_by_default(self, clock):
        """Test first call to next() waits (initial=False by default)."""
        # The first slot is one interval after the limiter was made
        _paced_calls(per_minute=120, calls=1)

    def test_first_call_immediate_when_initial_true(self):
        """Test first call to next() goes through immediately (initial=True)."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)
        wait = limiter.next()
        assert wait == 0.0

    def test_rapid_calls_cause_waiting(self, clock):
        """Test rapid calls cause waiting."""
        # The second call waits for the next slot, one interval after the first
        _paced_calls(per_minute=120, calls=2)

    def test_waking_late_does_not_add_up(self, clock, monkeypatch):
        """Each slot counts from the one before, not from when that was taken."""
        wait = appinfra.rate_limit.wait

        def wait_and_wake_late(event, secs, stop):
            wait(event, secs, stop)
            time.sleep(0.1)

        monkeypatch.setattr(appinfra.rate_limit, "wait", wait_and_wake_late)
        limiter = RateLimiter(Mock(), per_minute=60)
        slot = limiter.last_t
        for _ in range(5):
            limiter.next()
        assert limiter.last_t == pytest.approx(slot + 5.0)

    def test_sufficient_delay_no_wait(self, clock):
        """Test sufficient delay between calls doesn't cause waiting."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        # First call
        limiter.next()

        # Wait for the rate limit delay
        time.sleep(1.1)  # Slightly more than 1 second (60 per minute = 1/sec)

        # Second call should not wait
        wait = limiter.next()
        assert wait == 0

    def test_logger_called_when_waiting(self, clock):
        """Test logger is called when waiting."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120, initial=False)

        # First call waits (and logs) because initial=False
        limiter.next()

        # Logger should have been called
        mock_logger.trace.assert_called_once()
        args, kwargs = mock_logger.trace.call_args
        assert "rate limiter wait" in args
        assert "extra" in kwargs
        assert "wait" in kwargs["extra"]

    def test_logger_not_called_when_slot_available(self, clock):
        """Test logger not called when slot is available (after waiting)."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        # First call waits
        limiter.next()
        mock_logger.reset_mock()

        # Wait for slot to become available
        time.sleep(1.1)

        # Second call - slot available, no wait
        limiter.next()

        # Logger should not have been called for second call
        mock_logger.trace.assert_not_called()


# =============================================================================
# Test leaving the wait: a stop, a cancel
# =============================================================================


def _waiting_logger(entered: threading.Event) -> Mock:
    """A logger that sets *entered* once a call is about to wait: it is traced."""
    lg = Mock()
    lg.trace.side_effect = lambda *args, **kwargs: entered.set()
    return lg


def _in_thread(call: Callable[[], object]) -> tuple[threading.Thread, list[object]]:
    """Run *call* on a started thread; the list gets what it returns or raises."""
    ended: list[object] = []

    def run() -> None:
        try:
            ended.append(call())
        except Exception as e:
            ended.append(e)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, ended


class TestRateLimiterStop:
    """A caller that leaves gives up its place."""

    @pytest.mark.integration  # the wait is on a thread
    @pytest.mark.parametrize("make", [StopEvent, StopSignal])
    def test_a_stop_ends_next(self, make):
        entered, stop = threading.Event(), make()
        limiter = RateLimiter(_waiting_logger(entered), per_minute=1)
        slot = limiter.last_t

        thread, ended = _in_thread(lambda: limiter.next(stop=stop))
        assert entered.wait(LONG)
        assert limiter.last_t == slot + 60.0  # its slot is taken
        stop.set()
        thread.join(LONG)

        assert [type(end) for end in ended] == [StoppedError]
        assert limiter.last_t == slot  # and free again

    @pytest.mark.parametrize("make", [StopEvent, StopSignal])
    def test_a_stop_already_set_takes_no_slot(self, make):
        """Not even one that is free."""
        stop = make()
        stop.set()
        limiter = RateLimiter(Mock(), per_minute=1, initial=True)
        slot = limiter.last_t
        with pytest.raises(StoppedError):
            limiter.next(stop=stop)
        assert limiter.last_t == slot

    def test_a_stop_ends_a_loop_that_never_waits(self, clock):
        """Its work takes longer than an interval, so each slot is free."""
        stop, runs = StopEvent(), 0
        limiter = RateLimiter(Mock(), per_minute=6000)  # 10 ms
        with pytest.raises(StoppedError):
            for _ in range(10):
                limiter.next(stop=stop)
                runs += 1
                if runs == 3:
                    stop.set()
                time.sleep(0.02)  # the work
        assert runs == 3

    @pytest.mark.integration  # the waits are on threads
    def test_a_thread_behind_one_that_leaves_moves_up(self):
        first, second, stop = threading.Event(), threading.Event(), StopEvent()
        lg = _waiting_logger(first)
        limiter = RateLimiter(lg, per_minute=1200)  # 50 ms

        leaving, _ = _in_thread(lambda: limiter.next(stop=stop))
        assert first.wait(LONG)
        lg.trace.side_effect = lambda *args, **kwargs: second.set()
        staying, ended = _in_thread(limiter.next)
        assert second.wait(LONG)
        stop.set()

        leaving.join(LONG)
        staying.join(LONG)  # one nobody wakes would wait for good
        assert len(ended) == 1 and isinstance(ended[0], float)


@contextlib.contextmanager
def _stuck_in_line(
    limiter: RateLimiter,
) -> Iterator[tuple[asyncio.AbstractEventLoop, asyncio.Task[float]]]:
    """An anext() in line on a loop that then stands still, as a blocked one does."""
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda *_: None)  # for the task left pending
    try:
        stuck = loop.create_task(limiter.anext())
        loop.call_soon(loop.stop)  # one pass, which takes the task up to its wait
        loop.run_forever()
        assert not stuck.done()
        yield loop, stuck
    finally:
        loop.close()


def _gives_up() -> Mock:
    """A stop that comes after ten looks, should a wait never end by itself."""
    return Mock(is_set=Mock(side_effect=[False] * 10 + [True]))


class TestRateLimiterAnext:
    """anext(): next(), for a coroutine."""

    def test_it_waits_for_its_slot(self, clock):
        created = time.monotonic()
        limiter = RateLimiter(Mock(), per_minute=60)
        wait = asyncio.run(limiter.anext())
        assert time.monotonic() >= created + 1.0
        assert 0.0 < wait <= 1.0

    def test_a_free_slot_is_taken_at_once(self):
        limiter = RateLimiter(Mock(), per_minute=1, initial=True)
        assert asyncio.run(limiter.anext()) == 0.0

    def test_callers_get_their_slots_in_the_order_they_came(self, clock):
        async def run() -> list[int]:
            order: list[int] = []

            async def call(n: int) -> None:
                await limiter.anext()
                order.append(n)

            await asyncio.wait_for(asyncio.gather(*(call(n) for n in range(5))), LONG)
            return order

        limiter = RateLimiter(Mock(), per_minute=60)
        slot = limiter.last_t
        assert asyncio.run(run()) == [0, 1, 2, 3, 4]
        assert limiter.last_t == pytest.approx(slot + 5.0)

    def test_those_behind_one_cancelled_move_up(self, clock):
        async def run() -> None:
            first, *others = [asyncio.create_task(limiter.anext()) for _ in range(3)]
            await asyncio.sleep(0)  # each is in line
            first.cancel()
            await asyncio.wait_for(asyncio.gather(*others), LONG)
            assert first.cancelled()

        limiter = RateLimiter(Mock(), per_minute=60)
        slot = limiter.last_t
        asyncio.run(run())
        assert limiter.last_t == pytest.approx(slot + 2.0)  # two slots used, not three

    def test_those_behind_one_that_is_late_do_not_burst(self, clock):
        """A blocked event loop holds them all up; they go an interval apart then."""

        async def run() -> float:
            calls = [asyncio.create_task(limiter.anext()) for _ in range(3)]
            await asyncio.sleep(0)  # each is in line
            time.sleep(10.0)
            free = time.monotonic()
            await asyncio.wait_for(asyncio.gather(*calls), LONG)
            return time.monotonic() - free

        limiter = RateLimiter(Mock(), per_minute=60)
        assert asyncio.run(run()) >= 2.0 - 1e-9

    @pytest.mark.parametrize("closed", [False, True], ids=["blocked", "closed"])
    def test_one_stuck_with_its_loop_holds_up_nobody(self, clock, closed):
        limiter = RateLimiter(Mock(), per_minute=60)
        slot = limiter.last_t
        with _stuck_in_line(limiter) as (loop, _):
            if closed:
                loop.close()
            for _ in range(3):
                limiter.next(stop=_gives_up())
        assert limiter.last_t == pytest.approx(slot + 4.0)  # the stuck one's is lost

    def test_one_stuck_goes_an_interval_after_the_others(self, clock):
        """Once its loop runs again, its own slot being long past."""
        limiter = RateLimiter(Mock(), per_minute=60)
        with _stuck_in_line(limiter) as (loop, stuck):
            for _ in range(3):
                limiter.next(stop=_gives_up())
            free = limiter.last_t
            loop.run_until_complete(asyncio.wait_for(stuck, LONG))
        assert time.monotonic() >= free
        assert limiter.last_t >= free + 1.0 - 1e-9

    def test_one_late_gives_no_slots_to_those_stuck_behind_it(self, clock):
        limiter = RateLimiter(Mock(), per_minute=60)
        with (
            _stuck_in_line(limiter) as (loop, late),
            _stuck_in_line(limiter),
            _stuck_in_line(limiter),
        ):
            time.sleep(10.0)
            loop.run_until_complete(asyncio.wait_for(late, LONG))
            assert limiter.last_t <= time.monotonic() + 1.0

    def test_one_late_goes_behind_those_in_line(self, clock):
        """It does not push them back."""
        limiter = RateLimiter(Mock(), per_minute=60)
        slot = limiter.last_t
        with (
            _stuck_in_line(limiter) as (loop, late),
            _stuck_in_line(limiter),
            _stuck_in_line(limiter),
        ):
            time.sleep(2.5)  # the first slot is lost, the third yet to come
            loop.run_until_complete(asyncio.wait_for(late, LONG))
            assert time.monotonic() >= slot + 3.0
            assert limiter.last_t == pytest.approx(slot + 4.0)

    def test_waiting_takes_no_thread_and_cancelling_leaves_nothing(self):
        async def run() -> None:
            threads = threading.active_count()
            calls = [asyncio.create_task(limiter.anext()) for _ in range(100)]
            await asyncio.sleep(0)
            assert limiter.last_t == pytest.approx(slot + 100 * 60.0)
            assert threading.active_count() == threads
            for call in calls:
                call.cancel()
            await asyncio.wait(calls)

        limiter = RateLimiter(Mock(), per_minute=1)
        slot = limiter.last_t
        asyncio.run(run())
        assert limiter.last_t == slot

    def test_next_refuses_to_block_the_event_loop(self):
        async def run() -> None:
            limiter.next()

        limiter = RateLimiter(Mock(), per_minute=1)
        slot = limiter.last_t
        with pytest.raises(RuntimeError, match="anext"):
            asyncio.run(run())
        assert limiter.last_t == slot

    def test_nobody_passes_those_in_line(self):
        async def run() -> None:
            waiting = asyncio.create_task(limiter.anext())
            await asyncio.sleep(0)
            assert limiter.try_next() is False
            assert limiter.can_proceed() is False
            assert limiter.time_until_next(now=slot) == pytest.approx(60.0)
            waiting.cancel()
            await asyncio.wait([waiting])

        limiter = RateLimiter(Mock(), per_minute=1)
        slot = limiter.last_t
        asyncio.run(run())


# =============================================================================
# Test RateLimiter try_next() Method
# =============================================================================


class TestRateLimiterTryNext:
    """Test RateLimiter try_next() method."""

    def test_first_call_returns_false_by_default(self):
        """Test first call to try_next() returns False (initial=False by default)."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)
        # First call returns False because last_t is initialized to future time
        assert limiter.try_next() is False

    def test_first_call_returns_true_when_initial_true(self):
        """Test first call to try_next() returns True (initial=True)."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)
        assert limiter.try_next() is True

    def test_rapid_call_returns_false(self, clock):
        """Test rapid calls return False without blocking until slot available."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)  # 1 per second

        # Wait for slot to become available
        time.sleep(1.1)

        # First call after wait should succeed
        assert limiter.try_next() is True
        first_t = limiter.last_t

        # Immediate second call should fail without sleeping (non-blocking)
        with patch.object(appinfra.rate_limit.time, "sleep") as sleep:
            assert limiter.try_next() is False
        sleep.assert_not_called()
        # last_t should not have changed
        assert limiter.last_t == first_t

    def test_after_delay_returns_true(self, clock):
        """Test try_next() returns True after sufficient delay."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120)  # 0.5 second delay

        # Wait for initial slot to become available
        time.sleep(0.55)

        assert limiter.try_next() is True

        # Wait for the rate limit delay
        time.sleep(0.55)

        # Should succeed now
        assert limiter.try_next() is True

    def test_does_not_modify_state_on_false(self):
        """Test try_next() doesn't modify last_t when returning False."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        limiter.try_next()
        original_last_t = limiter.last_t

        # Multiple rapid calls should not change last_t
        for _ in range(5):
            limiter.try_next()

        assert limiter.last_t == original_last_t

    def test_updates_state_on_true(self, clock):
        """Test try_next() updates last_t when returning True."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120)

        limiter.try_next()
        first_t = limiter.last_t

        time.sleep(0.55)

        limiter.try_next()
        second_t = limiter.last_t

        assert second_t > first_t

    def test_non_blocking_behavior(self):
        """Test try_next() never blocks regardless of rate limit."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=1)  # Very slow: 60 second delay

        limiter.try_next()

        # Even with 60-second delay, try_next should return immediately
        start = time.monotonic()
        result = limiter.try_next()
        elapsed = time.monotonic() - start

        assert result is False
        assert elapsed < 0.01  # Should be near-instant


# =============================================================================
# Test RateLimiter can_proceed() Method
# =============================================================================


class TestRateLimiterCanProceed:
    """Test RateLimiter can_proceed() method."""

    def test_first_call_returns_false_by_default(self):
        """Test can_proceed() returns False initially (initial=False by default)."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)
        # Initially False because last_t is set to future time
        assert limiter.can_proceed() is False

    def test_first_call_returns_true_when_initial_true(self):
        """Test can_proceed() returns True initially (initial=True)."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)
        assert limiter.can_proceed() is True

    def test_does_not_modify_last_t_on_true(self, clock):
        """Test can_proceed() does NOT update last_t when returning True."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        # Wait for slot to become available
        time.sleep(1.1)
        original_last_t = limiter.last_t
        assert limiter.can_proceed() is True
        # last_t unchanged - slot not consumed
        assert limiter.last_t == original_last_t

    def test_does_not_modify_last_t_on_false(self):
        """Test can_proceed() does NOT update last_t when returning False."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        # Consume a slot first
        limiter.try_next()
        original_last_t = limiter.last_t

        # can_proceed() should return False and not modify last_t
        assert limiter.can_proceed() is False
        assert limiter.last_t == original_last_t

    def test_rapid_call_returns_false(self):
        """Test can_proceed() returns False immediately after try_next()."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)  # 1 per second

        # Consume a slot
        limiter.try_next()

        # Immediate can_proceed() should return False
        assert limiter.can_proceed() is False

    def test_after_delay_returns_true(self, clock):
        """Test can_proceed() returns True after sufficient delay."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120)  # 0.5 second delay

        # Wait for initial slot
        time.sleep(0.55)

        limiter.try_next()

        # Wait for the rate limit delay
        time.sleep(0.55)

        # Should return True now
        assert limiter.can_proceed() is True

    def test_multiple_calls_return_same_value(self, clock):
        """Test calling can_proceed() multiple times returns consistent value."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        # All should return False (initial=False by default)
        assert limiter.can_proceed() is False
        assert limiter.can_proceed() is False
        assert limiter.can_proceed() is False

        # Wait for slot to become available
        time.sleep(1.1)

        # Now all should return True
        assert limiter.can_proceed() is True
        assert limiter.can_proceed() is True

        # Consume a slot
        limiter.try_next()

        # After consumption - all should return False
        assert limiter.can_proceed() is False
        assert limiter.can_proceed() is False
        assert limiter.can_proceed() is False

    def test_non_blocking_behavior(self):
        """Test can_proceed() never blocks regardless of rate limit."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=1)  # Very slow: 60 second delay

        # Even with 60-second delay, can_proceed should return immediately
        start = time.monotonic()
        result = limiter.can_proceed()
        elapsed = time.monotonic() - start

        assert result is False  # Slot not available yet
        assert elapsed < 0.01  # Should be near-instant

    def test_consistent_with_try_next(self, clock):
        """Test can_proceed() returns True exactly when try_next() would succeed."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120)  # 0.5 second delay

        # Initially both would fail (initial=False by default)
        assert limiter.can_proceed() is False
        assert limiter.try_next() is False

        # Wait for slot to become available
        time.sleep(0.55)

        # Both would succeed now
        assert limiter.can_proceed() is True
        # Actually consume it to verify
        assert limiter.try_next() is True

        # Both would fail again
        assert limiter.can_proceed() is False


# =============================================================================
# Test RateLimiter time_until_next() Method
# =============================================================================


class TestRateLimiterTimeUntilNext:
    """Test RateLimiter time_until_next() method."""

    def test_returns_positive_when_slot_not_available(self):
        """Test time_until_next() returns positive value when rate limited."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)  # 1 per second

        # Initially, slot is not available (initial=False by default)
        remaining = limiter.time_until_next()
        assert remaining > 0
        assert remaining <= 1.0  # Should be at most the interval

    def test_returns_zero_when_slot_available(self):
        """Test time_until_next() returns 0.0 when slot is available."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)

        # With initial=True, slot is immediately available
        assert limiter.time_until_next() == 0.0

    def test_returns_zero_after_waiting(self, clock):
        """Test time_until_next() returns 0.0 after waiting for slot."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120)  # 0.5 second delay

        # Wait for slot to become available
        time.sleep(0.55)

        assert limiter.time_until_next() == 0.0

    def test_does_not_modify_state(self):
        """Test time_until_next() does NOT modify last_t."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)

        original_last_t = limiter.last_t

        # Call multiple times
        for _ in range(5):
            limiter.time_until_next()

        # last_t should be unchanged
        assert limiter.last_t == original_last_t

    def test_accepts_now_parameter(self):
        """Test time_until_next() accepts optional now parameter."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)

        # Consume a slot
        limiter.try_next()
        next_slot = limiter.last_t

        # Pass a specific time
        fake_now = next_slot - 0.3  # 0.3 seconds before next slot
        remaining = limiter.time_until_next(now=fake_now)
        assert 0.25 < remaining < 0.35  # Should be ~0.3 seconds

    def test_returns_zero_when_now_is_past_slot(self):
        """Test time_until_next() returns 0.0 when now is past next slot."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60, initial=True)

        # Consume a slot
        limiter.try_next()
        next_slot = limiter.last_t

        # Pass a time past the next slot
        fake_now = next_slot + 0.5
        remaining = limiter.time_until_next(now=fake_now)
        assert remaining == 0.0

    def test_consistent_with_can_proceed(self, clock):
        """Test time_until_next() is consistent with can_proceed()."""
        mock_logger = Mock()
        created = time.monotonic()
        limiter = RateLimiter(mock_logger, per_minute=120)  # 0.5s interval
        made = time.monotonic()

        # The first slot is one interval after the limiter was made: 0.5s on the fake clock
        before = time.monotonic()
        remaining = limiter.time_until_next()
        after = time.monotonic()
        assert max(0.0, created + 0.5 - after) <= remaining <= made + 0.5 - before

        # While time_until_next() > 0, can_proceed() should be False
        assert limiter.can_proceed() is False

        # Wait for slot
        time.sleep(0.55)

        # When time_until_next() == 0, can_proceed() should be True
        assert limiter.time_until_next() == 0.0
        assert limiter.can_proceed() is True

    def test_non_blocking_behavior(self):
        """Test time_until_next() never blocks regardless of rate limit."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=1)  # Very slow: 60 second delay

        # Even with 60-second delay, should return immediately
        start = time.monotonic()
        remaining = limiter.time_until_next()
        elapsed = time.monotonic() - start

        assert remaining > 0  # Slot not available
        assert elapsed < 0.01  # Should be near-instant

    def test_decreases_over_time(self, clock):
        """Test time_until_next() value decreases as time passes."""
        mock_logger = Mock()
        created = time.monotonic()
        limiter = RateLimiter(mock_logger, per_minute=60)  # 1s interval
        made = time.monotonic()

        def bracketed() -> tuple[float, float, float]:
            before = time.monotonic()
            remaining = limiter.time_until_next()
            return before, remaining, time.monotonic()

        # The slot is one interval after the limiter was made, and each reading counts
        # down to it: 1.0, then 0.75 after the sleep, on the fake clock
        before1, remaining1, after1 = bracketed()
        time.sleep(0.25)
        before2, remaining2, after2 = bracketed()

        assert max(0.0, created + 1.0 - after1) <= remaining1 <= made + 1.0 - before1
        assert max(0.0, created + 1.0 - after2) <= remaining2 <= made + 1.0 - before2
        assert remaining2 <= max(0.0, remaining1 - 0.25)


# =============================================================================
# Test Rate Limiting Calculations
# =============================================================================


class TestRateLimitingCalculations:
    """Test rate limiting calculations."""

    def test_60_per_minute_delay(self):
        """Test 60 per minute gives 1 second delay."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=60)
        delay = 60.0 / limiter.per_minute
        assert delay == 1.0

    def test_120_per_minute_delay(self):
        """Test 120 per minute gives 0.5 second delay."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=120)
        delay = 60.0 / limiter.per_minute
        assert delay == 0.5

    def test_30_per_minute_delay(self):
        """Test 30 per minute gives 2 second delay."""
        mock_logger = Mock()
        limiter = RateLimiter(mock_logger, per_minute=30)
        delay = 60.0 / limiter.per_minute
        assert delay == 2.0


# =============================================================================
# Test Integration Scenarios
# =============================================================================


class TestRateLimiterIntegration:
    """Test real-world rate limiter scenarios."""

    def test_rate_limiter_workflow(self, clock):
        """Test complete rate limiter workflow: every call waits for its slot."""
        # First operation waits (initial=False by default), and so does each one after
        _paced_calls(per_minute=120, calls=3)

    def test_rate_limiter_workflow_initial_false(self, clock):
        """Test rate limiter workflow with initial=False (all calls wait)."""
        _paced_calls(per_minute=120, calls=2, initial=False)

    def test_rate_limiter_with_variable_delays(self, clock):
        """Test rate limiter with variable delays between calls."""
        # 60/min = 1 per second, so delay between ops is 1.0s
        limiter = RateLimiter(Mock(), per_minute=60)
        limiter.next()
        time.sleep(0.3)  # work after the first call: 0.7s are left to its next slot
        assert limiter.next() <= 0.7 + 1e-9

    def test_multiple_operations_stay_within_rate(self, clock):
        """Test multiple operations stay within rate limit."""
        created = time.monotonic()
        limiter = RateLimiter(Mock(), per_minute=120)  # 2 per second = 0.5s delay

        for _ in range(10):
            limiter.next()

        # 10 ops at 0.5s each (first op waits too since initial=False)
        assert time.monotonic() >= created + 5.0 - 1e-9


# =============================================================================
# Test Backoff Initialization
# =============================================================================


class TestBackoffInitialization:
    """Test Backoff initialization."""

    def test_init_default_values(self):
        """Test initialization with default values."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger)
        assert backoff.base == 1.0
        assert backoff.max_delay == 60.0
        assert backoff.factor == 2.0
        assert backoff.jitter is True
        assert backoff._lg is mock_logger
        assert backoff.attempts == 0

    def test_init_custom_values(self):
        """Test initialization with custom values."""
        mock_logger = Mock()
        backoff = Backoff(
            mock_logger, base=0.5, max_delay=30.0, factor=3.0, jitter=False
        )
        assert backoff.base == 0.5
        assert backoff.max_delay == 30.0
        assert backoff.factor == 3.0
        assert backoff.jitter is False

    def test_init_logger_is_required(self):
        """Test logger is required as first parameter."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger)
        assert backoff._lg is mock_logger

    def test_init_rejects_non_positive_base(self):
        """Test that base must be positive."""
        mock_logger = Mock()
        with pytest.raises(ValueError, match="base must be positive"):
            Backoff(mock_logger, base=0)
        with pytest.raises(ValueError, match="base must be positive"):
            Backoff(mock_logger, base=-1.0)

    def test_init_rejects_non_positive_max_delay(self):
        """Test that max_delay must be positive."""
        mock_logger = Mock()
        with pytest.raises(ValueError, match="max_delay must be positive"):
            Backoff(mock_logger, max_delay=0)
        with pytest.raises(ValueError, match="max_delay must be positive"):
            Backoff(mock_logger, max_delay=-10.0)

    def test_init_rejects_factor_less_than_one(self):
        """Test that factor must be >= 1."""
        mock_logger = Mock()
        with pytest.raises(ValueError, match="factor must be >= 1"):
            Backoff(mock_logger, factor=0.5)
        with pytest.raises(ValueError, match="factor must be >= 1"):
            Backoff(mock_logger, factor=0)

    def test_init_accepts_factor_of_one(self):
        """Test that factor=1 is allowed (constant delay)."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, factor=1.0, jitter=False)
        assert backoff.factor == 1.0
        # All delays should be the same
        delays = [backoff.next_delay() for _ in range(3)]
        assert delays == [1.0, 1.0, 1.0]


# =============================================================================
# Test Backoff next_delay() Method
# =============================================================================


class TestBackoffNextDelay:
    """Test Backoff next_delay() method."""

    def test_exponential_growth_without_jitter(self):
        """Test delay grows exponentially without jitter."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=1.0, factor=2.0, jitter=False)

        delays = [backoff.next_delay() for _ in range(5)]

        assert delays == [1.0, 2.0, 4.0, 8.0, 16.0]

    def test_attempts_increment(self):
        """Test attempts counter increments with each call."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, jitter=False)

        assert backoff.attempts == 0
        backoff.next_delay()
        assert backoff.attempts == 1
        backoff.next_delay()
        assert backoff.attempts == 2
        backoff.next_delay()
        assert backoff.attempts == 3

    def test_max_delay_cap(self):
        """Test delay is capped at max_delay."""
        mock_logger = Mock()
        backoff = Backoff(
            mock_logger, base=1.0, max_delay=10.0, factor=2.0, jitter=False
        )

        # 1, 2, 4, 8, 10 (capped), 10 (capped)
        delays = [backoff.next_delay() for _ in range(6)]

        assert delays == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0]

    def test_the_delay_stays_at_max_delay_for_any_number_of_attempts(self):
        """Also past the 1024th, where 2.0 ** attempts no longer fits a float."""
        backoff = Backoff(Mock(), base=1.0, max_delay=10.0, factor=2.0, jitter=False)

        delays = [backoff.next_delay() for _ in range(1100)]

        assert set(delays[4:]) == {10.0}
        assert backoff.attempts == 1100

    def test_jitter_reduces_delay(self):
        """Test jitter reduces delay (multiplies by 0.0-1.0)."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=10.0, factor=1.0, jitter=True)

        # With full jitter, delay should be between 0.0 and 10.0
        delays = [backoff.next_delay() for _ in range(100)]

        for delay in delays:
            assert 0.0 <= delay <= 10.0

    def test_jitter_provides_randomness(self):
        """Test jitter produces different values."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=10.0, factor=1.0, jitter=True)

        delays = [backoff.next_delay() for _ in range(10)]
        backoff.reset()

        # Not all delays should be the same (statistical test)
        unique_delays = set(delays)
        assert len(unique_delays) > 1

    def test_custom_factor(self):
        """Test custom growth factor."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=1.0, factor=3.0, jitter=False)

        delays = [backoff.next_delay() for _ in range(4)]

        assert delays == [1.0, 3.0, 9.0, 27.0]


# =============================================================================
# Test Backoff wait() Method
# =============================================================================


class TestBackoffWait:
    """Test Backoff wait() method."""

    def test_wait_blocks_for_delay(self):
        """Test wait() actually sleeps for the delay."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=0.1, jitter=False)

        start = time.monotonic()
        delay = backoff.wait()
        elapsed = time.monotonic() - start

        assert delay == 0.1
        assert elapsed >= 0.09  # Allow small tolerance

    def test_wait_returns_delay(self):
        """Test wait() returns the delay value."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=0.05, jitter=False)

        delay = backoff.wait()
        assert delay == 0.05

    def test_wait_increments_attempts(self):
        """Test wait() increments attempt counter."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=0.01, jitter=False)

        assert backoff.attempts == 0
        backoff.wait()
        assert backoff.attempts == 1

    def test_wait_logs(self):
        """Test wait() logs the backoff."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=0.01, jitter=False)

        backoff.wait()

        mock_logger.trace.assert_called_once()
        args, kwargs = mock_logger.trace.call_args
        assert "backoff wait" in args
        assert "extra" in kwargs
        assert "delay" in kwargs["extra"]
        assert "attempt" in kwargs["extra"]
        assert kwargs["extra"]["attempt"] == 1

    def test_a_stop_ends_the_wait(self):
        """Test wait() given a stop ends with it; the attempt counts."""
        lg, stop = Mock(), StopEvent()
        lg.trace.side_effect = lambda *args, **kwargs: stop.set()  # about to wait
        backoff = Backoff(lg, base=LONG, jitter=False)
        with pytest.raises(StoppedError):
            backoff.wait(stop=stop)
        assert backoff.attempts == 1

    def test_a_stop_already_set_counts_no_attempt(self):
        """Test wait() changes and logs nothing once stopped."""
        lg, stop = Mock(), StopEvent()
        stop.set()
        backoff = Backoff(lg, base=LONG, jitter=False)
        with pytest.raises(StoppedError):
            backoff.wait(stop=stop)
        assert backoff.attempts == 0
        lg.trace.assert_not_called()


# =============================================================================
# Test Backoff reset() Method
# =============================================================================


class TestBackoffReset:
    """Test Backoff reset() method."""

    def test_reset_clears_attempts(self):
        """Test reset() sets attempts to 0."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, jitter=False)

        backoff.next_delay()
        backoff.next_delay()
        backoff.next_delay()
        assert backoff.attempts == 3

        backoff.reset()
        assert backoff.attempts == 0

    def test_reset_restarts_delay_sequence(self):
        """Test reset() restarts the delay sequence."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=1.0, factor=2.0, jitter=False)

        # Progress through sequence
        backoff.next_delay()  # 1
        backoff.next_delay()  # 2
        backoff.next_delay()  # 4

        backoff.reset()

        # Should start fresh
        assert backoff.next_delay() == 1.0
        assert backoff.next_delay() == 2.0


# =============================================================================
# Test Backoff Integration Scenarios
# =============================================================================


class TestBackoffIntegration:
    """Test real-world backoff scenarios."""

    def test_retry_loop_pattern(self):
        """Test typical retry loop usage pattern."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=0.01, max_delay=0.1, jitter=False)
        attempts = 0
        max_attempts = 5

        # Simulate retry loop
        while attempts < max_attempts:
            attempts += 1
            # Simulate failure
            if attempts < 3:
                backoff.wait()
            else:
                # Success on attempt 3
                backoff.reset()
                break

        assert attempts == 3
        assert backoff.attempts == 0  # Reset after success

    def test_success_reset_pattern(self):
        """Test backoff reset after successful operation."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=0.01, jitter=False)

        # Fail twice
        backoff.wait()
        backoff.wait()
        assert backoff.attempts == 2

        # Success - reset
        backoff.reset()
        assert backoff.attempts == 0

        # Next failure starts fresh
        delay = backoff.next_delay()
        assert delay == 0.01  # Back to base delay

    def test_delay_progression_with_jitter(self):
        """Test delay progression with jitter stays within bounds."""
        mock_logger = Mock()
        backoff = Backoff(
            mock_logger, base=1.0, max_delay=10.0, factor=2.0, jitter=True
        )

        # Expected base delays: 1, 2, 4, 8, 10, 10
        # With full jitter (0.0-1.0 multiplier), bounds are:
        expected_bounds = [
            (0.0, 1.0),  # attempt 0: base=1
            (0.0, 2.0),  # attempt 1: base=2
            (0.0, 4.0),  # attempt 2: base=4
            (0.0, 8.0),  # attempt 3: base=8
            (0.0, 10.0),  # attempt 4: base=10 (capped)
            (0.0, 10.0),  # attempt 5: base=10 (capped)
        ]

        for min_bound, max_bound in expected_bounds:
            delay = backoff.next_delay()
            assert min_bound <= delay <= max_bound, (
                f"Delay {delay} not in [{min_bound}, {max_bound}]"
            )

    def test_multiple_backoff_instances_independent(self):
        """Test multiple backoff instances don't share state."""
        mock_logger = Mock()
        backoff1 = Backoff(mock_logger, base=1.0, jitter=False)
        backoff2 = Backoff(mock_logger, base=2.0, jitter=False)

        backoff1.next_delay()
        backoff1.next_delay()

        assert backoff1.attempts == 2
        assert backoff2.attempts == 0

        delay2 = backoff2.next_delay()
        assert delay2 == 2.0  # Uses its own base

    @patch("appinfra.rate_limit.time.sleep")
    def test_wait_uses_calculated_delay(self, mock_sleep):
        """Test wait() sleeps for the calculated delay."""
        mock_logger = Mock()
        backoff = Backoff(mock_logger, base=5.0, factor=2.0, jitter=False)

        backoff.wait()
        mock_sleep.assert_called_once_with(5.0)

        mock_sleep.reset_mock()
        backoff.wait()
        mock_sleep.assert_called_once_with(10.0)
