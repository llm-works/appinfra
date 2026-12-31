# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Rate limiting functionality for controlling request frequency.

This module provides a RateLimiter class for implementing rate limiting
to control the frequency of operations or API calls, and a Backoff class
for implementing exponential backoff retry logic.
"""

import asyncio
import contextlib
import random
import threading
import time
from collections.abc import Callable, Iterator

from . import time as t
from .log import Logger
from .stop import StopLike, check_stop, sleep, wait


class _Caller:
    """A caller of next() or anext() waiting for its slot."""

    __slots__ = ("slot", "since", "waited", "_wake", "woken")

    def __init__(self, slot: float, since: float, wake: Callable[[], None]) -> None:
        """A caller come at *since*; *wake* has it look at its slot again."""
        self.slot = slot
        self.since = since
        self.waited = 0.0
        self._wake = wake
        self.woken = False  # and has not looked yet

    def move_up(self, slot: float) -> None:
        """Give it an earlier slot."""
        self.slot = slot
        if not self.woken:
            self.woken = True
            self._wake()


class RateLimiter:
    """
    Thread-safe rate limiter for controlling operation frequency.

    Provides functionality to limit the rate of operations to a specified
    number per minute, with automatic waiting when the rate limit is exceeded.
    All methods are safe to call concurrently from multiple threads.

    Callers get a slot each, in the order they came. One that is stopped or
    cancelled while it waits gives its slot up, and those behind it move up.
    """

    def __init__(self, lg: Logger, per_minute: float, initial: bool = False) -> None:
        """
        Initialize the rate limiter.

        Args:
            lg: Logger instance for rate limiting operations
            per_minute: Maximum number of operations per minute (e.g., 1/60 for once per hour)
            initial: Whether the first call goes through immediately (default False).
                If True, the first call skips the wait — useful when you want an
                immediate first execution. Matches ``Ticker(initial=...)`` semantics.

        Raises:
            ValueError: If per_minute is not positive.
        """
        if per_minute <= 0:
            raise ValueError("per_minute must be positive")
        self._lg = lg
        self.per_minute = per_minute
        # Reentrant: a GC pass under it may close an abandoned anext(), which
        # leaves the line
        self._lock = threading.RLock()
        now, interval = time.monotonic(), 60.0 / per_minute
        # The first slot that is nobody's
        self._last_t: float = now if initial else now + interval
        # The slot taken last; before any was, one interval before the first
        self._taken_t = self._last_t - interval
        # Those waiting, by their slots
        self._line: list[_Caller] = []

    @property
    def last_t(self) -> float:
        """Return the next available slot time (thread-safe)."""
        with self._lock:
            return self._last_t

    def next(self, *, stop: StopLike | None = None) -> float:
        """
        Wait for the next allowed operation time; returns the seconds waited.

        Args:
            stop: Ends the wait when set. Without one nothing does.

        Raises:
            StoppedError: Once *stop* is set, also if a slot is free: none is taken.
            RuntimeError: If the wait would block an event loop: ``await
                anext()`` is for there.
        """
        check_stop(stop, "stopped before taking a slot")
        woken = threading.Event()
        with self._in_line(woken.set) as caller:
            while (left := self._take(caller)) > 0:
                _check_off_loop()
                wait(woken, left, stop)
                woken.clear()
        return caller.waited

    async def anext(self) -> float:
        """next(), for a coroutine: it holds no thread, and a cancel ends the wait."""
        loop = asyncio.get_running_loop()
        woken = asyncio.Event()

        def wake() -> None:
            with contextlib.suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(woken.set)

        with self._in_line(wake) as caller:
            while (left := self._take(caller)) > 0:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(left):
                        await woken.wait()
                woken.clear()
        return caller.waited

    @contextlib.contextmanager
    def _in_line(self, wake: Callable[[], None]) -> Iterator[_Caller]:
        """A new caller, last in line until it takes its slot; it leaves the line
        if the block raises."""
        with self._lock:
            now = time.monotonic()
            slot = max(self._last_t, now)  # idle time saves up no slots
            ahead = slot - now
            caller = _Caller(slot, now, wake)
            self._line.append(caller)
            self._last_t = slot + 60.0 / self.per_minute
        try:
            if ahead > 0:
                self._lg.trace(
                    "rate limiter wait",
                    extra={"wait": t.delta.delta_str(ahead, precise=False)},
                )
            yield caller
        except BaseException:
            with self._lock:
                if caller in self._line:  # not interrupted just after its _take()
                    self._leave(caller)
            raise

    def _take(self, caller: _Caller) -> float:
        """Take *caller*'s slot if it has come: 0. Otherwise the seconds until then."""
        with self._lock:
            caller.woken = False
            now, interval = time.monotonic(), 60.0 / self.per_minute
            if now - caller.slot >= interval:
                # Its slot is past, and so may be those of others as late: each
                # gets a new one, or they would go all at once
                caller.slot = max(now, self._taken_t + interval)
                self._move_back(caller, interval)
            if now < caller.slot:
                return caller.slot - now
            caller.waited = max(0.0, caller.slot - caller.since)
            self._taken_t = caller.slot
            self._line.remove(caller)
            return 0.0

    def _move_back(self, caller: _Caller, interval: float) -> None:
        """Under the lock: keep those behind *caller* an interval apart. They need
        no waking: each looks at its slot again before it takes it."""
        free = caller.slot + interval
        for other in self._behind(caller):
            if other.slot >= free:
                return
            other.slot = free
            free += interval
        self._last_t = max(self._last_t, free)

    def _leave(self, caller: _Caller) -> None:
        """Under the lock: *caller* gives its slot up, and those behind it move up."""
        interval = 60.0 / self.per_minute
        free = max(caller.slot, time.monotonic(), self._taken_t + interval)
        behind = self._behind(caller)
        self._line.remove(caller)
        for other in behind:
            if other.slot <= free:
                return
            other.move_up(free)
            free += interval
        self._last_t = min(self._last_t, free)

    def _behind(self, caller: _Caller) -> list[_Caller]:
        """Under the lock: those in line after *caller*. A copy, as a GC pass may
        take one out of the line meanwhile."""
        return self._line[self._line.index(caller) + 1 :]

    def try_next(self) -> bool:
        """
        Non-blocking rate limit check.

        Checks if the rate limit allows an operation without blocking.
        If allowed, claims the slot and returns True.
        If rate limited, returns False without modifying state. Thread-safe.

        This method is useful for event loops that cannot block, such as
        message-processing loops that need to handle signals while rate-limiting
        operations.

        Returns:
            bool: True if operation is allowed (claims slot), False if rate limited.

        Example:
            if limiter.try_next():
                do_operation()
            else:
                # Skip this cycle, will retry on next loop iteration
                pass
        """
        delay = 60.0 / self.per_minute
        with self._lock:
            now = time.monotonic()
            if now >= self._last_t:
                # Slot available, claim next slot
                self._taken_t = now
                self._last_t = now + delay
                return True
            return False

    def can_proceed(self) -> bool:
        """
        Check if rate limit allows an operation (non-consuming).

        Unlike try_next(), this does NOT claim a slot.
        Use this for informational checks in event loops where you need to
        know availability without committing to an operation. Thread-safe.

        Returns:
            bool: True if a call would be allowed, False if rate limited.

        Example:
            while True:
                if limiter.can_proceed():
                    limiter.try_next()  # Actually claim the slot
                    do_operation()
                else:
                    handle_other_work()
        """
        with self._lock:
            return time.monotonic() >= self._last_t

    def time_until_next(self, now: float | None = None) -> float:
        """
        Get seconds until next slot is available.

        This method provides timing information for event loops that need to
        multiplex multiple event sources. Use the return value as a timeout
        for blocking operations like channel.recv() or select(). Thread-safe.

        Unlike can_proceed() which returns a boolean, this returns the actual
        time remaining, allowing callers to set precise timeouts.

        Args:
            now: Optional current time from time.monotonic(). If not provided,
                 time.monotonic() will be called. Pass this to avoid multiple
                 time.monotonic() calls when coordinating with other timers.
                 **IMPORTANT**: Must be from time.monotonic(), not time.time().

        Returns:
            float: Seconds until next slot is available.
                   Returns 0.0 if slot is available now.

        Example:
            while running:
                timeout = limiter.time_until_next()
                msg = channel.recv(timeout=timeout)
                if msg:
                    handle_message(msg)
                if limiter.try_next():
                    do_rate_limited_operation()
        """
        with self._lock:
            if now is None:
                now = time.monotonic()
            return max(0.0, self._last_t - now)


def _check_off_loop() -> None:
    """RuntimeError on an event loop's thread, which next() is not to block."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError("next() would block the event loop: await anext()")


class Backoff:
    """
    Exponential backoff for retry logic.

    Provides functionality to implement exponential backoff when retrying
    failed operations, with configurable base delay, maximum delay, growth
    factor, and optional jitter to avoid thundering herd problems.
    """

    def __init__(
        self,
        lg: Logger,
        base: float = 1.0,
        max_delay: float = 60.0,
        factor: float = 2.0,
        jitter: bool = True,
    ) -> None:
        """
        Initialize the backoff controller.

        Args:
            lg: Logger instance for backoff operations
            base: Initial delay in seconds (default: 1.0)
            max_delay: Maximum delay cap in seconds (default: 60.0)
            factor: Multiplier applied per attempt (default: 2.0)
            jitter: Whether to randomize delays to avoid thundering herd (default: True)

        Raises:
            ValueError: If base, max_delay, or factor have invalid values.
        """
        if base <= 0:
            raise ValueError("base must be positive")
        if max_delay <= 0:
            raise ValueError("max_delay must be positive")
        if factor < 1:
            raise ValueError("factor must be >= 1")
        self._lg = lg
        self.base = base
        self.max_delay = max_delay
        self.factor = factor
        self.jitter = jitter
        self._attempts = 0

    @property
    def attempts(self) -> int:
        """Return the current attempt count."""
        return self._attempts

    def next_delay(self) -> float:
        """
        Calculate the next backoff delay and increment attempt count.

        The delay is calculated as: min(base * (factor ** attempts), max_delay)
        If jitter is enabled, the delay is multiplied by a random factor
        between 0.0 and 1.0 (full jitter pattern).

        Returns:
            float: The calculated delay in seconds.
        """
        try:
            delay = min(self.base * (self.factor**self._attempts), self.max_delay)
        except OverflowError:  # the power is past the largest float
            delay = self.max_delay
        if self.jitter:
            delay = delay * random.uniform(0.0, 1.0)
        self._attempts += 1
        return delay

    def wait(self, *, stop: StopLike | None = None) -> float:
        """
        Wait for the next delay, that of next_delay(); returns it.

        Args:
            stop: Ends the wait when set. Without one nothing does.

        Raises:
            StoppedError: If *stop* is set while waiting.
        """
        delay = self.next_delay()
        self._lg.trace(
            "backoff wait",
            extra={
                "delay": t.delta.delta_str(delay, precise=False),
                "attempt": self._attempts,
            },
        )
        sleep(delay, stop)
        return delay

    def reset(self) -> None:
        """Reset the attempt counter after a successful operation."""
        self._attempts = 0
