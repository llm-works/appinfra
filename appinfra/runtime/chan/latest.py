# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Latest: one value, the newest, for any number of readers."""

from __future__ import annotations

import asyncio
import functools
import threading
from collections.abc import Callable
from typing import Any, Generic, TypeVar

from ...stop import StopLike
from .chan import Chan
from .deadline import check_valid, deadline_in, time_left
from .errors import ClosedError, StoppedError
from .waiter import (
    LoopWaiter,
    Nudge,
    Outcome,
    ThreadWaiter,
    Waiter,
    Waiters,
    _nothing,
    apark,
    check_off_io,
    park,
)

T = TypeVar("T")


class Latest(Generic[T]):
    """One value, the newest: read with ``get()``, and waited on by any number
    of readers, each woken at every ``set()``.

    A reader may miss a value that another follows: for a state, not for
    events that must each arrive. ``follow()`` has a Chan set it. After
    ``close()`` the value stays readable.

    Example:
        level = Latest(0)
        level.follow(levels)  # a Chan[int], of this process or another
        level.wait(lambda at: at >= 2, timeout=5)
    """

    __slots__ = ("_lock", "_value", "_sets", "_closed", "_error", "_waiters")

    def __init__(self, value: T) -> None:
        """A Latest holding *value*."""
        # May be taken under the lock of a Chan or a link: takes neither
        self._lock = threading.Lock()
        self._value = value
        self._sets = 0  # set() calls so far: which value a reader has seen
        self._closed = False
        self._error: BaseException | None = None  # what closed it, if an error did
        self._waiters = Waiters()

    def get(self) -> T:
        """The value now."""
        return self._value

    def set(self, value: T) -> None:
        """Make *value* the value and wake every reader; ignored once closed."""
        with self._lock:
            if self._closed:
                return
            self._value = value
            self._sets += 1
            self._waiters.settle_all(Outcome.DONE)

    def close(self) -> None:
        """Keep the value for good, ending the waits for another; idempotent."""
        self._end(None)

    def _end(self, error: BaseException | None) -> None:
        """close(), the waits raising *error*; None for a ClosedError."""
        with self._lock:
            if not self._closed:
                self._closed, self._error = True, error
                self._waiters.settle_all(Outcome.CLOSED)

    def is_closed(self) -> bool:
        """True once closed."""
        return self._closed

    def follow(self, chan: Chan[T]) -> Callable[[], None]:
        """Have each value received from *chan* set this, and the end of *chan*
        close it; returns what ends that. *chan* may be of another process.

        It takes the values as a receiver does: another receiver of *chan*
        would get some of them in its place. One that cannot cross from there
        closes this too, its waits raising why.

        Raises:
            ClosedError: If the process *chan* was made in is known here to
                have ended; found out later, that closes this.
        """
        return chan._feed(_Follower(self, chan))

    def wait(
        self,
        until: Callable[[T], bool],
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> T:
        """Wait up to *timeout* seconds for a value *until* is true of; returns it.

        Raises:
            ClosedError: If it is closed on a value *until* is not true of.
            Exception: In its place, why a followed value could not cross.
            StoppedError: If *stop* is set meanwhile.
            TimeoutError: If no such value has come in time.
            RuntimeError: If the wait would block an event loop:
                ``awaited()`` is for there.
        """
        check_valid(timeout)
        deadline = deadline_in(timeout)
        while True:
            fits, value, seen = self._read(until)
            if fits:
                return value
            left = time_left(deadline)
            if left != 0 and asyncio._get_running_loop() is not None:
                raise RuntimeError(
                    "wait() may block the event loop; await awaited(), or pass "
                    "timeout=0"
                )
            if left != 0:
                check_off_io("Latest.wait()")
            waiter = ThreadWaiter()
            if self._enter(waiter, seen, left):
                park(waiter, functools.partial(self._leave, waiter), left, stop)
                _check(waiter)

    async def awaited(
        self,
        until: Callable[[T], bool],
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> T:
        """wait(), for a coroutine, on any event loop."""
        check_valid(timeout)
        deadline = deadline_in(timeout)
        while True:
            fits, value, seen = self._read(until)
            if fits:
                return value
            left = time_left(deadline)
            waiter = LoopWaiter(asyncio.get_running_loop())
            if self._enter(waiter, seen, left):
                leave = functools.partial(self._leave, waiter)
                await apark(waiter, leave, left, stop)
                _check(waiter)

    def _read(self, until: Callable[[T], bool]) -> tuple[bool, T, int]:
        """Whether *until* is true of the value, the value, and the sets so far;
        raises if it is not and no other comes."""
        with self._lock:
            value, seen, closed = self._value, self._sets, self._closed
        fits = until(value)
        if closed and not fits:
            raise self._error or ClosedError("closed: no value comes after this one")
        return fits, value, seen

    def _enter(self, waiter: Waiter, seen: int, timeout: float | None) -> bool:
        """Queue *waiter* for the next set(); False if one came since *seen*.
        TimeoutError for a *timeout* of 0, which waits for nothing."""
        with self._lock:
            if timeout == 0:  # first: values may keep coming
                raise TimeoutError("no such value yet")
            if self._sets != seen or self._closed:
                return False
            self._waiters.append(waiter)
        return True

    def _leave(self, waiter: Waiter, outcome: Outcome) -> None:
        """End *waiter*'s wait with *outcome*, unless it is settled already."""
        with self._lock:
            self._waiters.leave(waiter, outcome)

    def _on_set(self, wake: Callable[[], None]) -> Callable[[], None]:
        """Call *wake*, which wakes a wait elsewhere, at the first set() or
        close(), at once if one has come; returns what ends that."""
        nudge = Nudge(wake)
        with self._lock:
            if not self._sets and not self._closed:
                self._waiters.append(nudge)
                return functools.partial(self._leave, nudge, Outcome.GONE)
        wake()
        return _nothing


def _check(waiter: Waiter) -> None:
    """Raise the error *waiter*'s wait ended on, if any; a close is read anew."""
    if waiter.outcome is Outcome.STOPPED:
        raise StoppedError("stopped while waiting")
    if waiter.outcome is Outcome.TIMEOUT:
        raise TimeoutError("no such value yet")


class _Follower(Waiter):
    """A Latest's receiver on a Chan: each value handed to it sets the Latest,
    and the Chan's end closes it. Settled under the lock of the Chan, or of
    the link to its home."""

    __slots__ = ("_latest", "_chan")

    stays = True

    def __init__(self, latest: Latest[Any], chan: Chan[Any]) -> None:
        """The follower of *latest* on *chan*."""
        super().__init__()
        self._latest = latest
        # Held while it follows: a proxy no longer held here is released at
        # its home
        self._chan = chan

    def settle(self, outcome: Outcome) -> None:
        """Take a value and stay pending, for the next one; or end."""
        if outcome is Outcome.DONE:
            self._latest.set(self.value)
            return
        self.outcome = outcome
        if outcome is Outcome.CLOSED:
            self._latest.close()
        elif outcome is Outcome.FAILED:
            self._latest._end(self.value)

    def wake(self) -> None:
        """Nothing waits on it."""
