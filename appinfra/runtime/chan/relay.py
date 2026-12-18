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

    def begin(
        self, pending: Pending, args: tuple[Any, ...], timeout: float | None
    ) -> None:
        """Make the call, its waiter woken once it is answered."""

    def cancel(self, pending: Pending) -> None:
        """Cancel the call at its home, which still answers it."""

    def abandon(self, pending: Pending) -> None:
        """No one takes the answer: cancel the call, or give its value back."""

    def give_back(self, object_id: int, value: Any, seq: int) -> None:
        """Return *value*, received from *object_id*, to its home at *seq*."""


class Relayed(Waiter):
    """A near call made again on the far link; its wake() answers the near one."""

    __slots__ = ("call", "far", "pending", "_relays")

    def __init__(self, relays: Relays, call: Call, far: Far, object_id: int) -> None:
        """The relay of *call* to *object_id* across *far*, not made there yet."""
        super().__init__()
        self.call = call
        self.far = far
        self.pending = Pending(object_id, call.op, self)  # the far call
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
        self._closed = False

    def start(
        self, call: Call, far: Far, object_id: int, args: tuple[Any, ...]
    ) -> None:
        """Make *call* on *object_id* across *far*; answered as that one is.
        Raises if *far* is closed, or *args* cannot cross it."""
        waiter = Relayed(self, call, far, object_id)
        with self._lock:
            if self._closed:
                return
            self._waiting[call.call_id] = waiter
        try:
            far.begin(waiter.pending, args, call.timeout)
        except BaseException:
            with self._lock:
                self._waiting.pop(call.call_id, None)
            raise

    def cancel(self, call_id: int) -> None:
        """Cancel the relayed call *call_id*, if it is one still waiting."""
        with self._lock:
            waiter = self._waiting.get(call_id)
        if waiter is not None:
            waiter.far.cancel(waiter.pending)

    def close(self) -> None:
        """The near link is ending: its calls are answered no more, and the
        values on their way to it are lost."""
        with self._lock:
            self._closed = True
            waiting, self._waiting = list(self._waiting.values()), {}
        for waiter in waiting:
            waiter.far.abandon(waiter.pending)

    def _answered(self, waiter: Relayed) -> None:
        """Answer the near call of *waiter*, whose far call was answered. Under
        the far link's lock: posts, and waits for nothing."""
        call_id, answer = waiter.call.call_id, waiter.pending.answer
        with self._lock:
            self._waiting.pop(call_id, None)
            closed = self._closed
        if not closed:
            self._post(_result(call_id, answer))


def _result(call_id: int, answer: Decoded) -> Result:
    """The near Result for the far *answer*."""
    if answer.error is not None:
        return Result(call_id, error=answer.error)
    if answer.cancelled:
        return Result(call_id, cancelled=True)
    return Result(call_id, value=answer.value, seq=answer.seq)
