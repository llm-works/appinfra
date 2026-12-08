# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The waiting side of a send or receive that has to wait: a thread, or a
coroutine on an event loop; the queue it waits in, and the wait itself."""

from __future__ import annotations

import asyncio
import contextlib
import enum
import threading
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from typing import Any

from ..current import _current_token


class Outcome(enum.Enum):
    """How a wait ended; set under the lock of what it waits on."""

    PENDING = enum.auto()
    DONE = enum.auto()  # the value was handed over
    CLOSED = enum.auto()
    FAILED = enum.auto()  # a value could not cross; the waiter's value is why
    STOPPED = enum.auto()  # the task's token was stopped
    TIMEOUT = enum.auto()
    GONE = enum.auto()  # the waiter left: cancelled, or interrupted


class Waiter(ABC):
    """One send or receive waiting on a channel, settled under its lock: once,
    unless it stays.

    A sender's waiter carries the value to hand over; a receiver's gets it."""

    __slots__ = ("value", "seq", "outcome")

    # True of a receiver that waits on after each value it is handed, which
    # it keeps at once: a Latest's, following a Chan
    stays = False

    def __init__(self, value: Any = None) -> None:
        """A pending waiter, carrying *value* if it is a sender's."""
        self.value = value
        # A receiver's: the number of *value* in the send order
        self.seq = 0
        self.outcome = Outcome.PENDING

    def claim(self) -> bool:
        """Whether the channel that popped this waiter may settle it."""
        return True

    def settle(self, outcome: Outcome) -> None:
        """Set how the wait ended and wake the waiting side."""
        self.outcome = outcome
        self.wake()

    @abstractmethod
    def wake(self) -> None:
        """Let the waiting side resume; from any thread, once."""


class ThreadWaiter(Waiter):
    """A thread blocked in wait() until wake()."""

    __slots__ = ("_lock",)

    def __init__(self, value: Any = None) -> None:
        """A pending waiter, carrying *value* if it is a sender's."""
        super().__init__(value)
        self._lock = threading.Lock()
        self._lock.acquire()

    def wake(self) -> None:
        """Release the thread."""
        self._lock.release()

    def wait(self, timeout: float | None) -> bool:
        """Block until woken or *timeout* seconds pass; False on the timeout."""
        return self._lock.acquire(timeout=-1 if timeout is None else timeout)


class LoopWaiter(Waiter):
    """A coroutine awaiting a future on its event loop."""

    __slots__ = ("loop", "future")

    def __init__(self, loop: asyncio.AbstractEventLoop, value: Any = None) -> None:
        """A pending waiter on *loop*, carrying *value* if it is a sender's."""
        super().__init__(value)
        self.loop = loop
        self.future: asyncio.Future[None] = loop.create_future()

    def wake(self) -> None:
        """Resolve the future, from any thread."""
        # _get_running_loop(): None off a loop, without the exception
        # get_running_loop() raises on every wake from a thread. Private; see
        # chan._check_off_loop() for why it is used and its fallback
        if asyncio._get_running_loop() is self.loop:
            self._resolve()
            return
        # RuntimeError: the loop is closed, and the coroutine gone with it
        with contextlib.suppress(RuntimeError):
            self.loop.call_soon_threadsafe(self._resolve)

    def _resolve(self) -> None:
        """On the loop: resolve the future, unless the coroutine was cancelled."""
        if not self.future.done():
            self.future.set_result(None)


class Waiters(deque[Waiter]):
    """The waiters queued on one source, in the order they came. Read and
    changed under the source's lock."""

    __slots__ = ()

    def first(self) -> Waiter | None:
        """Pop the first waiter that may still be settled, or None."""
        while self:
            waiter = self.popleft()
            if waiter.claim():
                return waiter
        return None

    def settle_all(self, outcome: Outcome) -> None:
        """Settle every waiter with *outcome*; none is left."""
        while (waiter := self.first()) is not None:
            waiter.settle(outcome)

    def leave(self, waiter: Waiter, outcome: Outcome) -> None:
        """End *waiter*'s wait with *outcome*, unless it is settled already."""
        if waiter.outcome is Outcome.PENDING:
            self.remove(waiter)
            waiter.settle(outcome)


# Ends a wait with an outcome, unless it has ended already
Leave = Callable[[Outcome], None]


def park(waiter: ThreadWaiter, leave: Leave, timeout: float | None) -> None:
    """Block until *waiter* is woken: by its source, or by *leave*, called
    with TIMEOUT after *timeout* and STOPPED as the calling task's token stops.
    On an interrupt *leave* is called with GONE."""
    try:
        remove = _on_stop(lambda: leave(Outcome.STOPPED))
        try:
            if not waiter.wait(timeout):
                leave(Outcome.TIMEOUT)
        finally:
            remove()
    except BaseException:
        leave(Outcome.GONE)
        raise


async def apark(waiter: LoopWaiter, leave: Leave, timeout: float | None) -> None:
    """park(), awaiting; GONE on a cancel."""
    try:
        remove = _on_stop(lambda: leave(Outcome.STOPPED))
        timer = None
        if timeout is not None:
            timer = waiter.loop.call_later(timeout, leave, Outcome.TIMEOUT)
        try:
            await waiter.future
        finally:
            remove()
            if timer is not None:
                timer.cancel()
    except BaseException:
        leave(Outcome.GONE)
        raise


def _on_stop(fn: Callable[[], None]) -> Callable[[], None]:
    """Call *fn* when the calling task's token stops; returns the unregister."""
    token = _current_token()
    if token is None:
        return _noop
    return token._on_stop(fn)


def _noop() -> None:
    """Unregisters nothing."""
