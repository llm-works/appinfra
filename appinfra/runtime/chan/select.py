# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""select(): wait until one of several channel operations can complete, and
complete exactly that one, like Go's select."""

from __future__ import annotations

import asyncio
import contextlib
import random
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from ..errors import StoppedError
from .chan import (
    Chan,
    _check_off_loop,
    _check_timeout,
    _check_valid,
    _on_stop,
)
from .errors import ClosedError
from .promise import Promise
from .proxy import _ChanProxy
from .waiter import LoopWaiter, Outcome, ThreadWaiter, Waiter


@dataclass(frozen=True)
class Recv:
    """A select case: receive from *chan*, a Chan or a Promise.

    A Promise's case completes once it is settled or failed, and gives the
    Promise itself: its ``wait(0)`` returns the value or raises the error.
    """

    chan: Chan[Any] | Promise[Any]

    def __post_init__(self) -> None:
        """Raise TypeError if *chan* is homed in another process."""
        _check_local(self.chan)


@dataclass(frozen=True)
class Send:
    """A select case: send *value* on *chan*."""

    chan: Chan[Any]
    value: Any

    def __post_init__(self) -> None:
        """Raise TypeError if *chan* is a Promise, or a proxy of a Chan homed
        elsewhere."""
        if isinstance(self.chan, Promise):
            raise TypeError("a Promise is settled with settle(); select takes a Recv")
        _check_local(self.chan)


def _check_local(source: Chan[Any] | Promise[Any]) -> None:
    """Raise TypeError if *source* is homed in another process: a select
    cannot wait on one."""
    kind = "Promise" if isinstance(source, Promise) else "Chan"
    if isinstance(_chan(source), _ChanProxy):
        raise TypeError(
            f"select() cannot wait on a {kind} from a process other than its home"
        )


def _chan(source: Chan[Any] | Promise[Any]) -> Chan[Any]:
    """The channel a case waits on: *source*, or the one of a Promise."""
    return source._chan if isinstance(source, Promise) else source


def _received(case: Recv | Send, value: Any) -> Any:
    """What a receive of *value* by *case* gives: the value, or the Promise."""
    # Not its outcome: raised from here, an error it was failed with would pass
    # for the select's own timeout, stop or closed channel
    return case.chan if isinstance(case.chan, Promise) else value


def select(*cases: Recv | Send, timeout: float | None = None) -> tuple[int, Any]:
    """Complete exactly one of *cases*, waiting until one can.

    Returns the case's position and the value received (None for a send, the
    Promise itself for one); among cases ready at once one is chosen at random.
    *timeout* 0 means do not wait, the only one accepted on an event loop's thread.

    Raises:
        ClosedError: If the chosen case's channel is closed (drained, for a
            receive); its index names the case.
        StoppedError: If the task's token is stopped while waiting.
        TimeoutError: If no case can complete within *timeout*.
    """
    _check_off_loop(timeout, "select")
    sel = _Select(ThreadWaiter(), cases)
    done = sel.start(timeout)
    return done if done is not None else sel.block(timeout)


async def aselect(*cases: Recv | Send, timeout: float | None = None) -> tuple[int, Any]:
    """select(), awaiting on the loop, where any *timeout* is accepted."""
    _check_valid(timeout)
    sel = _Select(LoopWaiter(asyncio.get_running_loop()), cases)
    done = sel.start(timeout)
    return done if done is not None else await sel.wait(timeout)


class _Entry(Waiter):
    """A case of a waiting select, queued in its channel."""

    __slots__ = ("select", "index", "chan", "queue")

    def __init__(self, select: _Select, index: int, case: Recv | Send) -> None:
        """The entry of case *index* of *select*."""
        super().__init__(case.value if isinstance(case, Send) else None)
        self.select = select
        self.index = index
        self.chan = _chan(case.chan)
        # Made under the channel's lock: start() holds it
        sending = not isinstance(case, Recv)
        self.queue: deque[Waiter] = self.chan._queue(sending)

    def claim(self) -> bool:
        """Win the select for this case, unless it was won or ended already."""
        return self.select.claim(self)

    def wake(self) -> None:
        """Wake the select's waiting side."""
        self.select.waiter.wake()


class _Select:
    """One select: who completed it, its entries, and the waiter they share."""

    __slots__ = ("_lock", "waiter", "cases", "entries", "fired")

    def __init__(self, waiter: Waiter, cases: Sequence[Recv | Send]) -> None:
        """A select of *cases*, waiting with *waiter*."""
        if not cases:
            raise ValueError("select needs a case")
        self._lock = threading.Lock()  # taken under a channel's lock, or alone
        self.waiter = waiter
        self.cases = cases
        self.entries: list[_Entry] = []
        # The entry whose channel completed it, or how it ended otherwise
        self.fired: _Entry | Outcome | None = None

    def claim(self, by: _Entry | Outcome) -> bool:
        """Record *by* as the select's end, if it has none yet."""
        with self._lock:
            if self.fired is not None:
                return False
            self.fired = by
            return True

    def start(self, timeout: float | None) -> tuple[int, Any] | None:
        """Complete a ready case, or queue an entry for each and return None."""
        chans = {id(chan): chan for chan in (_chan(c.chan) for c in self.cases)}
        with contextlib.ExitStack() as locks:
            for key in sorted(chans):
                locks.enter_context(chans[key]._lock)
            order = list(range(len(self.cases)))
            random.shuffle(order)
            for index in order:
                ready, value = _try(self.cases[index], index)
                if ready:
                    return index, value
            _check_timeout(timeout)
            for index in order:
                entry = _Entry(self, index, self.cases[index])
                entry.queue.append(entry)
                self.entries.append(entry)
        return None

    def block(self, timeout: float | None) -> tuple[int, Any]:
        """Block the thread until a case completes or the wait ends."""
        waiter = cast(ThreadWaiter, self.waiter)
        try:
            remove = _on_stop(lambda: self.leave(Outcome.STOPPED))
            try:
                if not waiter.wait(timeout):
                    self.leave(Outcome.TIMEOUT)
            finally:
                remove()
        except BaseException:
            self.gone()
            raise
        finally:
            self.unqueue()
        return self.result()

    async def wait(self, timeout: float | None) -> tuple[int, Any]:
        """Await until a case completes or the wait ends."""
        waiter = cast(LoopWaiter, self.waiter)
        try:
            remove = _on_stop(lambda: self.leave(Outcome.STOPPED))
            timer = None
            if timeout is not None:
                timer = waiter.loop.call_later(timeout, self.leave, Outcome.TIMEOUT)
            try:
                await waiter.future
            finally:
                remove()
                if timer is not None:
                    timer.cancel()
        except BaseException:
            self.gone()
            raise
        finally:
            self.unqueue()
        return self.result()

    def leave(self, outcome: Outcome) -> None:
        """End the wait with *outcome*, unless a case completed first."""
        if self.claim(outcome):
            self.waiter.wake()

    def gone(self) -> None:
        """The waiting side left on an exception: a value received goes back."""
        if self.claim(Outcome.GONE):
            return
        fired = self.fired
        if isinstance(fired, _Entry) and fired.queue is fired.chan._receivers:
            with fired.chan._lock:  # the claim and the hand-over hold it
                if fired.outcome is Outcome.DONE:
                    fired.chan._return(fired.value, fired.seq)

    def unqueue(self) -> None:
        """Take every entry still queued out of its channel."""
        for entry in self.entries:
            with entry.chan._lock, contextlib.suppress(ValueError):
                entry.queue.remove(entry)

    def result(self) -> tuple[int, Any]:
        """The completed case's position and value; raises how the wait ended."""
        fired = self.fired
        if fired is Outcome.STOPPED:
            raise StoppedError("task stopped")
        if fired is Outcome.TIMEOUT:
            raise TimeoutError("no case ready")
        entry = cast(_Entry, fired)
        chan = entry.chan
        with chan._lock:  # claimed and settled under it: settled now
            outcome = entry.outcome
            received = outcome is Outcome.DONE and entry.queue is chan._receivers
            if received:
                chan._kept_locked()  # the value handed to this case is kept
        if outcome is Outcome.CLOSED:
            error = ClosedError("channel closed")
            error.index = entry.index
            raise error
        if not received:
            return entry.index, None
        return entry.index, _received(self.cases[entry.index], entry.value)


def _try(case: Recv | Send, index: int) -> tuple[bool, Any]:
    """Complete *case*, case *index* of a select, if it can be at once."""
    try:
        if isinstance(case, Recv):
            ready, value, _ = _chan(case.chan)._take()
            return ready, _received(case, value) if ready else None
        return case.chan._put(case.value), None
    except ClosedError as e:
        e.index = index
        raise
