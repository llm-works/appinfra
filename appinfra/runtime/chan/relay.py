# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Calls relayed from one link to another: a Chan made in one process and
used in a third is reached through this one, which holds its proxy.

A call of the near side on that proxy is made again on the far link, the one
to the Chan's home, and its answer posted back."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Protocol

from .link import Call, Result
from .pending import Decoded, Pending
from .waiter import Waiter


class Far(Protocol):
    """This process's end of the far link: an Endpoint."""

    def relay(
        self, call: Call, object_id: int, args: tuple[Any, ...], waiter: Relayed
    ) -> None:
        """Make *call* on *object_id*, *waiter* woken once it is answered."""

    def cancel(self, pending: Pending) -> None:
        """Cancel the call at its home, which still answers it."""

    def abandon(self, pending: Pending) -> None:
        """No one takes the answer: cancel the call, or give its value back."""

    def taken(self, pending: Pending) -> None:
        """The value the call received was kept, or dropped."""

    def give_back(self, pending: Pending, answer: Decoded) -> None:
        """Return the value the call received to its home."""


class Relayed(Waiter):
    """A near call made again on the far link; its wake() answers the near one."""

    __slots__ = ("call", "far", "pending", "_relays")

    def __init__(self, relays: Relays, call: Call, far: Far) -> None:
        """The relay of *call* over *far*, not made there yet."""
        super().__init__()
        self.call = call
        self.far = far
        self.pending: Pending | None = None  # the far call, set by Far.relay()
        self._relays = relays

    def wake(self) -> None:
        """The far call was answered, or its link ended."""
        self._relays._answered(self)


class Relays:
    """The calls of one link's other side, the near one, on Chans homed across
    other links."""

    def __init__(self, post: Callable[[Result], None]) -> None:
        """Results go out through *post*, which must neither wait nor raise."""
        self._post = post
        # Guards the tables and _closed. Taken under a far link's lock: no
        # call to a far link is made holding it
        self._lock = threading.Lock()
        self._waiting: dict[int, Relayed] = {}  # by near call id: not answered
        # Receives whose value was posted to the near side: in flight until
        # its Taken or Return comes, or the near link ends
        self._handed: dict[int, Relayed] = {}
        self._closed = False

    def start(
        self, call: Call, far: Far, object_id: int, args: tuple[Any, ...]
    ) -> None:
        """Make *call* on *object_id* across *far*; answered as that one is."""
        waiter = Relayed(self, call, far)
        with self._lock:
            if self._closed:
                return
            self._waiting[call.call_id] = waiter
        try:
            far.relay(call, object_id, args, waiter)
        except Exception as e:  # the far link is closed, or a value cannot cross
            with self._lock:
                self._waiting.pop(call.call_id, None)
            self._post(Result(call.call_id, error=e))

    def cancel(self, call_id: int) -> None:
        """Cancel the relayed call *call_id*, if it is one still waiting."""
        with self._lock:
            waiter = self._waiting.get(call_id)
        if waiter is not None and waiter.pending is not None:
            waiter.far.cancel(waiter.pending)

    def taken(self, call_id: int) -> bool:
        """The near side kept, or dropped, the value of the relayed receive
        *call_id*; False if it is none."""
        waiter = self._pop_handed(call_id)
        if waiter is None or waiter.pending is None:
            return False
        waiter.far.taken(waiter.pending)
        return True

    def give_back(self, call_id: int) -> bool:
        """The near side gave the value of the relayed receive *call_id* back;
        False if it is none."""
        waiter = self._pop_handed(call_id)
        if waiter is None or waiter.pending is None:
            return False
        waiter.far.give_back(waiter.pending, waiter.pending.answer)
        return True

    def close(self) -> None:
        """The near link is ending: its calls are answered no more, and the
        values in flight to it are lost."""
        with self._lock:
            self._closed = True
            waiting, self._waiting = list(self._waiting.values()), {}
            handed, self._handed = list(self._handed.values()), {}
        for waiter in waiting:
            if waiter.pending is not None:
                waiter.far.abandon(waiter.pending)
        for waiter in handed:
            if waiter.pending is not None:
                waiter.far.taken(waiter.pending)

    def _pop_handed(self, call_id: int) -> Relayed | None:
        """Take the relayed receive *call_id* out of flight; None if it is none."""
        with self._lock:
            return self._handed.pop(call_id, None)

    def _answered(self, waiter: Relayed) -> None:
        """Answer the near call of *waiter*, whose far call was answered. Under
        the far link's lock: posts, and waits for nothing."""
        pending = waiter.pending
        assert pending is not None  # set before the far call was posted
        call_id, answer = waiter.call.call_id, pending.answer
        received = waiter.call.op == "recv" and answer.received
        with self._lock:
            self._waiting.pop(call_id, None)
            closed = self._closed
            if received and not closed:
                self._handed[call_id] = waiter
        if answer.lost or (received and closed):
            waiter.far.taken(pending)  # no one gets the value
        if not closed:
            self._post(_result(call_id, answer))


def _result(call_id: int, answer: Decoded) -> Result:
    """The near Result for the far *answer*."""
    if answer.error is not None:
        return Result(call_id, error=answer.error)
    if answer.cancelled:
        return Result(call_id, cancelled=True)
    return Result(call_id, value=answer.value, seq=answer.seq)
