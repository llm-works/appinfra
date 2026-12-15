# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Promise: a value settled one time, and waited for by any number of callers,
in any process of the runtime.

Example:
    def index(done: Promise[int]) -> None:  # runs in a process of its own
        done.settle(build_index())

    done = Promise[int]()
    rt.spawn(index, done, target=Target.ISOLATED)
    try:
        count = done.wait(timeout=30)
    except TimeoutError:
        done.settle(0)  # gave up; ignored if the task settled it meanwhile
        count = done.wait(0)  # whichever came first, the same for every caller
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Generator
from typing import Any, Generic, TypeVar, cast

from .chan import _UNSET, Chan, _KeepingChan, _UnsendableError
from .deadline import check_valid
from .link import describe
from .proxy import homed_elsewhere
from .waiter import Outcome, StopLike, Waiter

T = TypeVar("T")

_Outcome = tuple[Any, BaseException | None]


class _OutcomeChan(_KeepingChan[_Outcome]):
    """A Promise's Chan: an outcome lost on its way here settles it with why."""

    __slots__ = ()

    def _undeliverable(self, error: BaseException) -> None:
        """Settle with _not_sent(*error*), unless settled already."""
        outcome = _not_sent(error)
        cast(BaseException, outcome[1]).__cause__ = error  # in this process: kept
        with self._lock:
            self._state.put(outcome)


class _Settled(Waiter):
    """Waits for a Promise's outcome, then posts a reaction; never if it
    leaves first."""

    __slots__ = ("_chan", "_post", "_react")

    def __init__(
        self,
        chan: Chan[_Outcome],
        post: Callable[[Callable[[], None]], None],
        react: Callable[[], None],
    ) -> None:
        """A waiter on *chan*, reacting with *react* through *post*."""
        super().__init__()
        self._chan = chan
        self._post = post
        self._react = react

    def wake(self) -> None:
        """Post the reaction once handed the outcome; nothing once it left."""
        if self.outcome is Outcome.DONE:
            self._post(self._run)

    def _run(self) -> None:
        """Keep the outcome handed to it, as a receive does, then react."""
        self._chan._kept()
        self._react()


class Promise(Generic[T]):
    """A value settled one time: the first ``settle()`` or ``fail()`` is final,
    and a later one is ignored.

    Waited for with ``wait()`` in blocking code and ``await promise`` in a
    coroutine, by any number of callers and as often as wanted: each gets the
    same value, or has the same error raised. Sent into a process task it
    crosses as a Chan does, and is settled and waited for from there too.
    """

    __slots__ = ("_chan", "_outcome")

    def __init__(self) -> None:
        """A Promise not yet settled."""
        self._chan: Chan[_Outcome] = _OutcomeChan()
        self._outcome: _Outcome = _UNSET  # once read here: it never changes

    def settle(self, value: T) -> None:
        """Settle with *value*, unless it is settled already; never waits."""
        self._give((value, None))

    def fail(self, error: BaseException) -> None:
        """Settle with *error*, for every wait to raise, unless it is settled
        already; never waits."""
        self._give((None, error))

    def is_settled(self) -> bool:
        """True once the value or the error is set.

        Raises:
            RuntimeError: On an event loop's thread, in another process than
                the one the promise was made in.
            ClosedError: If that process has ended before this copy read the
                outcome.
        """
        return self._outcome is not _UNSET or len(self._chan) > 0

    def wait(self, timeout: float | None = None, *, stop: StopLike | None = None) -> T:
        """Wait up to *timeout* seconds for the value. A *timeout* of 0 waits
        for nothing.

        Raises:
            BaseException: The error it was failed with.
            TimeoutError: If it is not settled in time.
            StoppedError: If *stop* is set meanwhile.
            ClosedError: If the process it was made in has ended before this
                copy read the outcome.
            RuntimeError: If the wait would block an event loop: ``await
                promise`` is for there.
        """
        check_valid(timeout)
        if self._outcome is _UNSET:
            self._outcome = self._received(timeout, stop)
        return self._unpack()

    def __await__(self) -> Generator[Any, None, T]:
        """``await promise``: wait(), on any event loop; asyncio.wait_for bounds it."""
        return self._awaited().__await__()

    async def _awaited(self) -> T:
        """The value, awaited until it is settled."""
        if self._outcome is _UNSET:
            self._outcome = await self._chan.arecv()
        return self._unpack()

    def _received(self, timeout: float | None, stop: StopLike | None) -> _Outcome:
        """The outcome, waited for up to *timeout*; on an event loop's thread,
        only one that is there already."""
        if timeout == 0 or asyncio._get_running_loop() is None:
            return self._chan.recv(timeout, stop=stop)
        try:
            return self._chan.recv(0)
        except TimeoutError:
            raise RuntimeError(
                "wait() may block the event loop; await the promise, or pass timeout=0"
            ) from None

    def _homed_here(self) -> bool:
        """True for a promise made in this process, not a copy of another's."""
        return not homed_elsewhere(self._chan)

    def _when_settled(
        self, post: Callable[[Callable[[], None]], None], react: Callable[[], None]
    ) -> Callable[[], None] | None:
        """Have *post* call *react* once this promise, one of this process, is
        settled; the reaction reads the outcome with wait(0). Returns what
        undoes that, or None, queuing nothing, if it is settled already.

        Raises:
            TypeError: For a promise made in another process.
        """
        if not self._homed_here():
            raise TypeError("the promise must be made in this process")
        chan = self._chan
        waiter = _Settled(chan, post, react)
        with chan._lock:
            if chan._state.take()[0]:
                return None
            queue = chan._state.queue(sending=False)
            queue.append(waiter)
        return functools.partial(chan._leave, waiter, queue, Outcome.GONE)

    def _give(self, outcome: _Outcome) -> None:
        """Send *outcome*, which the Chan keeps if it is the first."""
        # Never raises for a Chan that is full or gone: this one keeps or drops
        # what it is sent, and a copy's is posted, dropped once its link ended
        try:
            self._chan._offer(outcome)
        except _UnsendableError as e:  # it does not pickle, to cross to its home
            self._chan._offer(_not_sent(e.error))

    def _unpack(self) -> T:
        """The value, or raise the error; only once read."""
        value, error = self._outcome
        if error is not None:
            raise error
        return cast(T, value)

    def __reduce__(self) -> tuple[Any, ...]:
        """Its Chan alone crosses: a copy reads the outcome for itself."""
        return (_rebuilt, (self._chan,))


def _rebuilt(chan: Chan[_Outcome]) -> Promise[Any]:
    """A Promise on *chan*, as one crosses into another process."""
    promise: Promise[Any] = Promise.__new__(Promise)
    promise._chan = chan
    promise._outcome = _UNSET
    return promise


def _not_sent(error: BaseException) -> _Outcome:
    """The outcome that says why one could not cross: *error*, which may be
    user code's and fail to print."""
    return None, RuntimeError(f"the promise could not be settled: {describe(error)}")
