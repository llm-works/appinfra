# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Chan holds, and how a value moves through it: its buffer, its
waiting senders and receivers, the values handed over and given back. It
takes no lock and waits for nothing: its Chan does both."""

from __future__ import annotations

import bisect
from collections import deque
from typing import Any, Generic, NoReturn, SupportsIndex, TypeVar

from .errors import ClosedError
from .waiter import Outcome, Waiter, Waiters

T = TypeVar("T")


class _Unused(deque[Any]):
    """The shared empty deque a channel holds until it makes its own; read-only."""

    __slots__ = ()

    def append(self, x: Any) -> NoReturn:
        """Refused: see _refused()."""
        _refused()

    def appendleft(self, x: Any) -> NoReturn:
        """Refused: see _refused()."""
        _refused()

    def extend(self, iterable: Any) -> NoReturn:
        """Refused: see _refused()."""
        _refused()

    def extendleft(self, iterable: Any) -> NoReturn:
        """Refused: see _refused()."""
        _refused()

    def insert(self, i: SupportsIndex, x: Any) -> NoReturn:
        """Refused: see _refused()."""
        _refused()


def _refused() -> NoReturn:
    """Raise RuntimeError: the shared empty container is never filled."""
    raise RuntimeError("a channel's container is made on first use, not shared")


_UNUSED: deque[Any] = _Unused()


class _NoWaiters(_Unused, Waiters):
    """The shared empty Waiters a channel holds until one waits; read-only."""

    __slots__ = ()


_NO_WAITERS: Waiters = _NoWaiters()


class State(Generic[T]):
    """A Chan's values and waiters. Every method and field is used under the
    Chan's lock, which the caller holds.

    put() and take() complete at once or report that the caller has to wait,
    as a Waiter in queue(); a Waiter is settled once."""

    __slots__ = (
        "capacity",
        "_buffer",
        "_given_back",
        "_sent",
        "closed",
        "inflight",
        "senders",
        "receivers",
    )

    def __init__(self, capacity: int | None) -> None:
        """The state of a channel buffering up to *capacity* values."""
        self.capacity = capacity
        # Each container below is _UNUSED until its first value or waiter
        # (put(), _returned(), queue()): a channel only made and
        # closed, as a done signal is, makes none.
        # Each value with its number in the send order, as for the values
        # given back
        self._buffer: deque[tuple[int, T]] = _UNUSED
        # Values taken by receivers that left before having them, by their
        # number: received before the buffer, in send order. A value is taken
        # only from the front of the buffer, or handed over while it is empty,
        # so every value given back was sent before all the buffer holds
        self._given_back: deque[tuple[int, T]] = _UNUSED
        self._sent = 0  # values put so far, numbering them in send order
        self.closed = False
        # Values handed to waiting receivers, which may still give them back
        # (_hand()): until each is kept or back, a closed channel is not
        # drained, and its receivers wait instead of ending
        self.inflight = 0
        # Waiters in the order they came. A waiter that leaves early (timeout,
        # stop, cancel) is removed in O(n); handing over pops the first
        self.senders = _NO_WAITERS
        self.receivers = _NO_WAITERS

    def put(self, value: T) -> bool:
        """Hand over or buffer *value*; False if the sender has to wait."""
        if self.closed:
            raise ClosedError("send on a closed channel")
        receiver = self.receivers.first()
        if receiver is not None:
            self._hand(receiver, value, self._number())
            return True
        buffer = self._buffer
        if self.capacity is None or len(buffer) < self.capacity:
            if buffer is _UNUSED:
                buffer = self._buffer = deque()
            buffer.append((self._number(), value))
            return True
        return False

    def take(self) -> tuple[bool, Any, int]:
        """(True, value, its send number), or (False, None, 0) to wait."""
        if self._given_back:
            # Frees no buffer slot: a waiting sender still waits
            seq, value = self._given_back.popleft()
            return True, value, seq
        if self._buffer:
            seq, value = self._buffer.popleft()
            # Its slot is free now. The buffer never holds more than the
            # capacity; the refill relies on that, so it checks. Unbounded,
            # no sender ever waits
            if self.capacity is not None and len(self._buffer) < self.capacity:
                sender = self.senders.first()
                if sender is not None:
                    self._buffer.append((self._number(), sender.value))
                    sender.settle(Outcome.DONE)
            return True, value, seq
        sender = self.senders.first()
        if sender is not None:
            sender.settle(Outcome.DONE)
            return True, sender.value, self._number()
        # Drained: closed, empty, and nothing in flight that may come back
        if self.closed and not self.inflight:
            raise ClosedError("receive on a closed channel")
        return False, None, 0

    def _number(self) -> int:
        """The number of the value being put, in the send order."""
        self._sent += 1
        return self._sent

    def queue(self, sending: bool) -> Waiters:
        """The queue of waiting senders, or receivers, made on first use."""
        if sending:
            if self.senders is _NO_WAITERS:
                self.senders = Waiters()
            return self.senders
        if self.receivers is _NO_WAITERS:
            self.receivers = Waiters()
        return self.receivers

    def _returned(self) -> deque[tuple[int, T]]:
        """The values given back, made on first use."""
        if self._given_back is _UNUSED:
            self._given_back = deque()
        return self._given_back

    def give_back(self, value: Any, seq: int) -> None:
        """Put *value* back, to be received at *seq* in the send order."""
        self.inflight -= 1
        receiver = self.receivers.first()
        if receiver is not None:
            # Receivers wait only while nothing is given back: it is next
            self._hand(receiver, value, seq)
        else:
            at = bisect.bisect_right(self._given_back, seq, key=lambda e: e[0])
            self._returned().insert(at, (seq, value))

    def _hand(self, receiver: Waiter, value: Any, seq: int) -> None:
        """Hand *value* to *receiver*: in flight until kept or given back."""
        self.inflight += 1
        receiver.value = value
        receiver.seq = seq
        receiver.settle(Outcome.DONE)
        if receiver.stays:
            self.receivers.append(receiver)
            self.kept()

    def out(self) -> None:
        """A value take() returned to a receive that did not wait is in flight
        until kept or given back."""
        self.inflight += 1

    def kept(self) -> None:
        """A receiver kept the value handed to it while it waited."""
        self.inflight -= 1
        if self.closed and not self.inflight and not self._given_back:
            self.receivers.settle_all(Outcome.CLOSED)

    def close(self) -> None:
        """Close it, once: waiting senders end CLOSED, and receivers too
        unless a value in flight may still come back."""
        if self.closed:
            return
        self.closed = True
        self.senders.settle_all(Outcome.CLOSED)
        if not self.inflight:
            self.receivers.settle_all(Outcome.CLOSED)

    def buffered(self) -> int:
        """The values buffered, not counting those of senders still waiting."""
        return len(self._buffer) + len(self._given_back)


class KeepingState(State[T]):
    """The state of a Chan that keeps the first value sent for good: a take
    gives that value and leaves it there, and a later put is dropped."""

    __slots__ = ("_held",)

    def __init__(self, capacity: int | None) -> None:
        """A state holding no value yet."""
        super().__init__(capacity)
        # The value kept, with its number in the send order; the buffer, a
        # queue, is never used
        self._held: tuple[int, T] | None = None

    def put(self, value: T) -> bool:
        """Keep *value* and hand it to every waiting receiver, unless one is
        kept already; never has the sender wait."""
        if self._held is None:
            seq = self._number()
            self._held = (seq, value)
            while (receiver := self.receivers.first()) is not None:
                self._hand(receiver, value, seq)
        return True

    def take(self) -> tuple[bool, Any, int]:
        """(True, the value kept, 1), or (False, None, 0) to wait."""
        if self._held is not None:
            seq, value = self._held
            return True, value, seq
        return False, None, 0

    def give_back(self, value: Any, seq: int) -> None:
        """A receiver left without the value handed to it, which is kept here."""
        self.inflight -= 1

    def close(self) -> None:
        """Ignored: it is never closed, so the value kept stays readable."""

    def buffered(self) -> int:
        """1 once a value is kept, else 0."""
        return 0 if self._held is None else 1
