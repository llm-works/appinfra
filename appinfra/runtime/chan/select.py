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
from dataclasses import dataclass, field
from typing import Any, cast

from ..errors import StoppedError
from .chan import (
    Chan,
    _check_off_loop,
    _check_timeout,
    _check_valid,
    _on_stop,
    _Snapshot,
    _snapshot,
)
from .errors import ClosedError
from .proxy import _ChanProxy
from .waiter import LoopWaiter, Outcome, ThreadWaiter, Waiter


@dataclass(frozen=True)
class Recv:
    """A select case: receive from *chan*."""

    chan: Chan[Any]

    def __post_init__(self) -> None:
        """Refuse a case the select cannot decide here.

        Raises:
            TypeError: If *chan* is a proxy of a process Chan homed elsewhere.
        """
        _check_local(self.chan)


@dataclass(frozen=True)
class Send:
    """A select case: send *value* on *chan*. On a process Chan the value
    is snapshotted here, each select of the case sending a copy of its own,
    as send() does: a value that cannot be pickled raises here."""

    chan: Chan[Any]
    value: Any
    # What the case sends: on a process Chan a snapshot of the value
    _payload: Any = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Refuse a case the select cannot decide here, and take what it
        sends.

        Raises:
            TypeError: If *chan* is a proxy of a process Chan homed elsewhere.
        """
        _check_local(self.chan)
        payload = _snapshot(self.value) if self.chan._process else self.value
        object.__setattr__(self, "_payload", payload)

    def _value(self) -> Any:
        """What the case sends in one select: on a process Chan a new copy
        each call, so a receiver changing one changes no later send."""
        payload = self._payload
        return payload.restore() if isinstance(payload, _Snapshot) else payload


def _check_local(chan: Any) -> None:
    """Refuse a case on a proxy: its operations are decided at the Chan's
    home, in another process, where this select cannot take exactly one.

    Raises:
        TypeError: If *chan* is a proxy.
    """
    if isinstance(chan, _ChanProxy):
        raise TypeError(
            "select() cannot wait on a process Chan from a process other than its home"
        )


def select(*cases: Recv | Send, timeout: float | None = None) -> tuple[int, Any]:
    """Wait until one of *cases* can complete, complete it alone, and return
    its position and the value received (None for a send). Among cases ready
    at once one is chosen at random, so none starves the others.

    *timeout* bounds the wait as for Chan.recv(); 0 means do not wait, as
    Go's default case. On an event loop's thread, only timeout=0 is accepted.

    Raises:
        ClosedError: If the chosen case's channel is closed (drained, for a
            receive); its index names the case.
        StoppedError: If the task's token is stopped while waiting.
        TimeoutError: If no case can complete within *timeout*.
        ValueError: If there is no case, or *timeout* is negative.
        RuntimeError: If called on an event loop's thread with a timeout
            other than 0.
    """
    _check_off_loop(timeout, "select")
    sel = _Select(ThreadWaiter(), cases)
    done = sel.start(timeout)
    return done if done is not None else sel.block(timeout)


async def aselect(*cases: Recv | Send, timeout: float | None = None) -> tuple[int, Any]:
    """select(), awaiting on the loop. Raises as select(), except RuntimeError."""
    _check_valid(timeout)
    sel = _Select(LoopWaiter(asyncio.get_running_loop()), cases)
    done = sel.start(timeout)
    return done if done is not None else await sel.wait(timeout)


class _Entry(Waiter):
    """A case of a waiting select, queued in its channel. All of a select's
    entries share its waiter; the first channel to claim one completes it."""

    __slots__ = ("select", "index", "chan", "queue")

    def __init__(self, select: _Select, index: int, case: Recv | Send) -> None:
        """The entry of case *index* of *select*."""
        super().__init__(select.payloads[index])
        self.select = select
        self.index = index
        self.chan = case.chan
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

    __slots__ = ("_lock", "waiter", "cases", "payloads", "entries", "fired")

    def __init__(self, waiter: Waiter, cases: Sequence[Recv | Send]) -> None:
        """A select of *cases*, waiting with *waiter*."""
        if not cases:
            raise ValueError("select needs a case")
        self._lock = threading.Lock()  # taken under a channel's lock, or alone
        self.waiter = waiter
        self.cases = cases
        # What each send case sends in this select, None for a receive.
        # Made before any channel is locked: restoring a copy unpickles,
        # which runs the value's own code
        self.payloads = [c._value() if isinstance(c, Send) else None for c in cases]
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
        """Complete a ready case, chosen at random, or queue an entry for each
        case. All the channels are locked meanwhile, in one order for every
        select, so no value slips past between the check and the queueing,
        and no entry of this select is queued while it checks."""
        chans = {id(case.chan): case.chan for case in self.cases}
        with contextlib.ExitStack() as locks:
            for key in sorted(chans):
                locks.enter_context(chans[key]._lock)
            order = list(range(len(self.cases)))
            random.shuffle(order)
            for index in order:
                ready, value = _try(self.cases[index], index, self.payloads[index])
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
        """Await until a case completes or the wait ends; the timeout is a
        timer on the loop, as for Chan.arecv()."""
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
        """The waiting side left with an exception (a cancel, an interrupt).
        A case completed meanwhile stands, except that a value received is
        passed on, as Chan.arecv() does, so none is lost."""
        if self.claim(Outcome.GONE):
            return
        fired = self.fired
        if isinstance(fired, _Entry) and fired.queue is fired.chan._receivers:
            with fired.chan._lock:  # the claim and the hand-over hold it
                if fired.outcome is Outcome.DONE:
                    fired.chan._return(fired.value, fired.seq, counted=True)

    def unqueue(self) -> None:
        """Take every entry still queued out of its channel: a select in a
        loop over an idle channel leaves nothing behind."""
        for entry in self.entries:
            with entry.chan._lock, contextlib.suppress(ValueError):
                entry.queue.remove(entry)

    def result(self) -> tuple[int, Any]:
        """The completed case's position and value, or the error of how the
        wait ended."""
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
        return entry.index, entry.value if received else None


def _try(case: Recv | Send, index: int, payload: Any) -> tuple[bool, Any]:
    """Complete *case*, case *index* of a select, if it can be at once,
    sending *payload* if it is a send; under its channel's lock."""
    try:
        if isinstance(case, Recv):
            ready, value, _ = case.chan._take()
            return ready, value
        return case.chan._put(payload), None
    except ClosedError as e:
        e.index = index
        raise
