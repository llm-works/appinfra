# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The waiting side of a send or receive that has to wait: a thread, or a
coroutine on an event loop; the queue it waits in, and the wait itself."""

from __future__ import annotations

import asyncio
import contextlib
import enum
import functools
import os
import threading
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator
from typing import Any, Protocol, TypeVar, cast

from .deadline import deadline_in, time_left, unbounded
from .waits import Watcher, current_watcher, wait_of

# Seconds the main thread blocks at a time: the longest a signal that arrives
# just before it blocks goes unhandled
_SLICE = 0.1


class Outcome(enum.Enum):
    """How a wait ended; set under the lock of what it waits on."""

    PENDING = enum.auto()
    DONE = enum.auto()  # the value was handed over
    CLOSED = enum.auto()
    FAILED = enum.auto()  # a value could not cross; the waiter's value is why
    STOPPED = enum.auto()  # the stop given to the wait was set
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
        """Let the waiting side resume; from any thread."""


class StopLike(Protocol):
    """What a wait takes as ``stop=``: a StopSignal."""

    def is_set(self) -> bool:
        """True once set."""
        ...

    def _wakes(self, waiter: Waiter) -> Callable[[], None]:
        """Have the stop wake *waiter*, at once if it has come; returns what
        ends that. The woken side leaves its wait itself."""
        ...


class Nudge(Waiter):
    """What a Latest's queue holds for a wait elsewhere: settled, it wakes that
    wait's waiter, whose own outcome stays as it is."""

    __slots__ = ("_target",)

    def __init__(self, target: Waiter) -> None:
        """A nudge of *target*."""
        super().__init__()
        self._target = target

    def wake(self) -> None:
        """Wake the target's waiting side, unless the nudge was taken back."""
        if self.outcome is not Outcome.GONE:
            self._target.wake()


class Posted(Waiter):
    """A waiter that has another thread call a function once it is woken:
    rt-io, given its IO.call_soon. What reacts to a wake runs there, not on
    the thread that wakes."""

    __slots__ = ("_post", "_react")

    def __init__(
        self, post: Callable[[Callable[[], None]], None], react: Callable[[], None]
    ) -> None:
        """*react* is called through *post* each time the waiter is woken."""
        super().__init__()
        self._post = post
        self._react = react

    def wake(self) -> None:
        """Post the call; dropped once the thread posted to has ended."""
        self._post(self._react)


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
        # Not contextlib.suppress(): this runs at every hand-over
        try:  # noqa: SIM105
            self._lock.release()
        except RuntimeError:  # woken already: by its wait's end and by a stop
            pass

    def wait(self, timeout: float | None) -> bool:
        """Block until woken or *timeout* seconds pass; False on the timeout."""
        timeout = unbounded(timeout)
        lasts = timeout is None or timeout > _SLICE
        if lasts and threading.get_ident() == threading.main_thread().ident:
            return self._wait_in_slices(timeout)
        return self._lock.acquire(timeout=-1 if timeout is None else timeout)

    def _wait_in_slices(self, timeout: float | None) -> bool:
        """wait() on the main thread, which has signals to handle."""
        # Python runs signal handlers on this thread alone, between bytecodes. A
        # signal that arrives just before the lock blocks does not interrupt it:
        # its handler runs once the acquire returns, so none may block for long
        deadline = deadline_in(timeout)
        while True:
            left = time_left(deadline)
            if self._lock.acquire(
                timeout=_SLICE if left is None else min(left, _SLICE)
            ):
                return True
            if left is not None and left <= _SLICE:
                return False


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
        # chan._check_may_wait() for why it is used and its fallback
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

    def rearm(self) -> None:
        """On the loop, once woken: wait for the next wake."""
        self.future = self.loop.create_future()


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


# Marks a runtime's I/O threads (serves_io), which must not wait: rt-io
# delivers what ends the waits of its process, and the log thread what ends a
# child's log calls. rt_io marks rt-io alone, for on_io
_thread = threading.local()


def serves_io(rt_io: bool) -> None:
    """Mark the calling thread, for its life, as an I/O thread of the runtime,
    which must not wait; and as rt-io itself if *rt_io*."""
    _thread.serves_io = True
    _thread.rt_io = rt_io


def on_rt_io() -> bool:
    """Whether the calling thread is rt-io."""
    return getattr(_thread, "rt_io", False)


@contextlib.contextmanager
def serving_io() -> Iterator[None]:
    """Mark the calling thread as rt-io for the block, as it was after."""
    was = getattr(_thread, "serves_io", False), getattr(_thread, "rt_io", False)
    _thread.serves_io = _thread.rt_io = True
    try:
        yield
    finally:
        _thread.serves_io, _thread.rt_io = was


def check_off_io(what: str) -> None:
    """Refuse *what*, which waits, on a runtime's I/O thread."""
    if getattr(_thread, "serves_io", False):
        raise RuntimeError(
            f"{what} on {threading.current_thread().name}, a runtime thread that "
            "must not wait: what would end the wait may need it. Take the wait "
            "out of the caller's "
            "code that runs there: a log handler, a type's pickle methods "
            "(__reduce__, __getstate__, __setstate__), or the import of its module"
        )


# Set to 1 by the tests, before the runtime is imported: each function marked
# on_io records a call off rt-io in OFF_IO. Unset, on_io
# returns the function as it is. OFF_IO is this process's: a child inherits the
# variable and records its own calls, which nothing reads
CHECKS_ON_IO = os.environ.get("_APPINFRA_RT_CHECK_ON_IO") == "1"
OFF_IO: list[str] = []  # "<function> on <thread>", in the order they ran

_F = TypeVar("_F", bound=Callable[..., Any])


def on_io(fn: _F) -> _F:
    """Mark *fn* as running only on rt-io; see CHECKS_ON_IO."""
    if not CHECKS_ON_IO:
        return fn

    @functools.wraps(fn)
    def checked(*args: Any, **kwargs: Any) -> Any:
        if not on_rt_io():
            OFF_IO.append(f"{fn.__qualname__} on {threading.current_thread().name}")
        return fn(*args, **kwargs)

    return cast(_F, checked)


# Seconds a wait lasts before the caller's watcher is told of it. A call on a
# Chan homed in another process waits for the answer even where the Chan need
# not: that ends sooner, unless the home's process is busy
_BRIEF = 0.01


def is_brief(timeout: float | None) -> bool:
    """Whether a wait with *timeout* ends too soon for a watcher to be told."""
    return timeout is not None and timeout <= _BRIEF


def park(
    waiter: ThreadWaiter,
    leave: Leave,
    timeout: float | None,
    stop: StopLike | None,
    *,
    answered: bool = False,
) -> None:
    """Block until *waiter* is woken: by its source, or by *stop*. *leave* is
    called with TIMEOUT after *timeout*, STOPPED once *stop* is set, and GONE
    on an interrupt, or for RuntimeError on a runtime's I/O thread.

    The caller's watcher is told of a wait that lasts, unless it is *answered*:
    for what is on its way, whatever other tasks do."""
    try:
        check_off_io("a wait")
        remove = _nothing if stop is None else stop._wakes(waiter)
        try:
            watcher = None if answered else current_watcher()
            if watcher is None:
                woken = waiter.wait(timeout)
            else:
                woken = _wait_watched(waiter, timeout, watcher)
            if not woken:
                leave(Outcome.TIMEOUT)
            elif stop is not None and stop.is_set():
                leave(Outcome.STOPPED)
        finally:
            remove()
    except BaseException:
        leave(Outcome.GONE)
        raise


def _wait_watched(
    waiter: ThreadWaiter, timeout: float | None, watcher: Watcher
) -> bool:
    """waiter.wait(), *watcher* told of it once it has lasted."""
    if is_brief(timeout):
        return waiter.wait(timeout)
    if waiter.wait(_BRIEF):
        return True
    with wait_of(watcher):
        return waiter.wait(None if timeout is None else timeout - _BRIEF)


async def apark(
    waiter: LoopWaiter,
    leave: Leave,
    timeout: float | None,
    stop: StopLike | None,
    *,
    answered: bool = False,
) -> None:
    """park(), awaiting; GONE on a cancel."""
    try:
        remove = _nothing if stop is None else stop._wakes(waiter)
        timer = None
        if timeout is not None:
            timer = waiter.loop.call_later(timeout, leave, Outcome.TIMEOUT)
        try:
            if stop is not None and stop.is_set():
                await asyncio.sleep(0)  # a cancel sent with the stop lands here
            watcher = None if answered else current_watcher()
            if watcher is None:
                await waiter.future
            else:
                await _await_watched(waiter, watcher)
            if stop is not None and stop.is_set():
                leave(Outcome.STOPPED)
        finally:
            remove()
            if timer is not None:
                timer.cancel()
    except BaseException:
        leave(Outcome.GONE)
        raise


async def _await_watched(waiter: LoopWaiter, watcher: Watcher) -> None:
    """Await *waiter*'s future, *watcher* told of it once it has lasted."""
    told = False

    def tell() -> None:
        nonlocal told
        if waiter.future.done():  # already: the loop was busy
            return
        told = True
        watcher.wait_began()

    timer = waiter.loop.call_later(_BRIEF, tell)
    try:
        await waiter.future
    finally:
        timer.cancel()
        if told:
            watcher.wait_ended()


def _nothing() -> None:
    """Ends nothing: no stop was given."""
