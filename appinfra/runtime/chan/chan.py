# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chan: a one-way FIFO channel between tasks, on threads or on the loop."""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import functools
import io
import pickle
import threading
from collections import deque
from collections.abc import Callable, Generator
from typing import Any, Generic, NamedTuple, NoReturn, TypeVar, cast

from .. import fork
from ..deadline import _deadline, _left
from ..errors import StoppedError
from .errors import ClosedError
from .link import describe
from .waiter import (
    LoopWaiter,
    Outcome,
    StopLike,
    ThreadWaiter,
    Waiter,
    Waiters,
    apark,
    check_off_io,
    park,
)

T = TypeVar("T")
R = TypeVar("R")

_UNSET: Any = object()
# Held by Reply._give() alone, for two attribute operations: one for all replies
_ANSWERING = threading.Lock()


class Chan(Generic[T]):
    """A one-way FIFO channel, like Go's chan, between thread and loop tasks.

    A thread task calls ``send()``/``recv()``, a loop task awaits
    ``asend()``/``arecv()``; on an event loop's thread the blocking calls
    take only ``timeout=0``. *capacity* is the buffer: 0 hands each value
    over directly, None has no bound. After ``close()`` a send raises
    ClosedError, and a receive does once the buffer is drained, where
    iteration ends.

    A wait ends with TimeoutError after *timeout*, and with StoppedError once
    the stop given as ``stop=`` is set: without one it goes on past a stop of
    the task that waits. A channel can be handed to a process task unless
    made with ``process=False``.
    """

    __slots__ = (
        "_process",
        "_capacity",
        "_lock",
        "_buffer",
        "_given_back",
        "_sent",
        "_closed",
        "_inflight",
        "_senders",
        "_receivers",
    )

    def __init__(self, capacity: int | None, *, process: bool = True) -> None:
        """A channel buffering up to *capacity* values; None for no bound."""
        if capacity is not None and capacity < 0:
            raise ValueError(f"capacity must be 0 or more, or None, not {capacity}")
        self._process = process
        self._capacity = capacity
        self._lock = threading.Lock()
        # Each container below is _UNUSED until its first value or waiter
        # (_put(), _returned(), _queue()): a channel only made and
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
        self._closed = False
        # Values handed to waiting receivers, which may still give them back
        # (_hand()): until each is kept or back, a closed channel is not
        # drained, and its receivers wait instead of ending
        self._inflight = 0
        # Waiters in the order they came. A waiter that leaves early (timeout,
        # stop, cancel) is removed in O(n); handing over pops the first
        self._senders = _NO_WAITERS
        self._receivers = _NO_WAITERS

    def send(
        self, value: T, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> None:
        """Send *value*, waiting up to *timeout* seconds for room.

        Raises:
            ClosedError: If the channel is closed, also while waiting.
            StoppedError: If *stop* is set while waiting.
            TimeoutError: If there is no room after *timeout*.
            RuntimeError: If called on an event loop's thread with a timeout
                other than 0, on a bounded channel.
        """
        if self._capacity is None:
            _check_valid(timeout)  # Never waits: allowed on the loop as well
        else:
            _check_may_wait(timeout, "send")
        with self._lock:
            if self._put(value):
                return
            _check_timeout(timeout)
            waiter = ThreadWaiter(value)
            queue = self._queue(sending=True)
            queue.append(waiter)
        self._block(waiter, queue, timeout, stop)

    def recv(self, timeout: float | None = None, *, stop: StopLike | None = None) -> T:
        """Receive the next value, waiting up to *timeout* seconds for one.

        Raises:
            ClosedError: If the channel is closed and drained, also while waiting.
            StoppedError: If *stop* is set while waiting.
            TimeoutError: If there is no value after *timeout*.
            RuntimeError: If called on an event loop's thread with a timeout
                other than 0.
        """
        _check_may_wait(timeout, "recv")
        with self._lock:
            ready, value, _ = self._take()
            if ready:
                return cast(T, value)
            _check_timeout(timeout)
            waiter = ThreadWaiter()
            queue = self._queue(sending=False)
            queue.append(waiter)
        value = self._block(waiter, queue, timeout, stop)
        self._kept()
        return cast(T, value)

    async def asend(
        self, value: T, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> None:
        """Send *value*, awaiting up to *timeout* seconds for room. Raises as
        send(), except RuntimeError."""
        _check_valid(timeout)
        with self._lock:
            if self._put(value):
                return
            _check_timeout(timeout)
            waiter = LoopWaiter(asyncio.get_running_loop(), value)
            queue = self._queue(sending=True)
            queue.append(waiter)
        await self._await(waiter, queue, timeout, stop)

    async def arecv(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> T:
        """Receive the next value, awaiting up to *timeout* seconds for one.
        Raises as recv(), except RuntimeError."""
        _check_valid(timeout)
        with self._lock:
            ready, value, _ = self._take()
            if ready:
                return cast(T, value)
            _check_timeout(timeout)
            waiter = LoopWaiter(asyncio.get_running_loop())
            queue = self._queue(sending=False)
            queue.append(waiter)
        value = await self._await(waiter, queue, timeout, stop)
        self._kept()  # no await before it: a cancel cannot land in between
        return cast(T, value)

    def call(
        self,
        make: Callable[[Reply[R]], T],
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> R:
        """Send the request *make*(reply) and wait for its answer; *timeout*
        bounds the send and the wait together.

        Raises:
            BaseException: The error the request was failed with.
            TimeoutError: If the request was not sent, or not answered, in time.
            StoppedError: If *stop* is set meanwhile.
            ClosedError: If the channel is closed.
            RuntimeError: On an event loop's thread, unless *timeout* is 0,
                before anything is sent: acall() is for there.
        """
        _check_may_wait(timeout, "call")
        reply: Reply[R] = Reply()
        deadline = _deadline(timeout)
        request = make(reply)  # its time counts against the timeout too
        self.send(request, _left(deadline), stop=stop)
        return reply.wait(_left(deadline), stop=stop)

    async def acall(
        self,
        make: Callable[[Reply[R]], T],
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> R:
        """call(), on any event loop, which runs meanwhile; raises as call()."""
        _check_valid(timeout)
        reply: Reply[R] = Reply()
        deadline = _deadline(timeout)
        request = make(reply)
        await self.asend(request, _left(deadline), stop=stop)
        return await reply._awaited(_left(deadline), stop)

    def _offer(self, value: T) -> None:
        """Send *value* without waiting, from any thread or loop: TimeoutError if
        there is no room, ClosedError if closed. A proxy posts it instead, and
        raises _UnsendableError if it does not pickle."""
        self.send(value, timeout=0)

    def _undeliverable(self, error: BaseException) -> None:
        """A value sent here from another process was lost on its way: *error*.
        Its sender is told; nothing more here. Runs on rt-io: must not wait."""

    def close(self) -> None:
        """Close the channel; idempotent.

        Waiting senders raise ClosedError, their values not delivered;
        receivers do once the channel is drained.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._senders.settle_all(Outcome.CLOSED)
            if not self._inflight:
                self._receivers.settle_all(Outcome.CLOSED)

    def __len__(self) -> int:
        """The values buffered, not counting those of senders still waiting."""
        with self._lock:
            return len(self._buffer) + len(self._given_back)

    def __iter__(self) -> Chan[T]:
        """Iterate with recv() until the channel is closed and drained."""
        return self

    def __next__(self) -> T:
        """The next value; StopIteration once closed and drained."""
        try:
            return self.recv()
        except ClosedError:
            raise StopIteration from None

    def __aiter__(self) -> Chan[T]:
        """Iterate with arecv() until the channel is closed and drained."""
        return self

    async def __anext__(self) -> T:
        """The next value; StopAsyncIteration once closed and drained."""
        try:
            return await self.arecv()
        except ClosedError:
            raise StopAsyncIteration from None

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickle as a reference; TypeError outside a process task's start."""
        if not self._process:
            raise TypeError(_LOCAL_ONLY)
        reference = getattr(_starting, "reference", None)
        if reference is not None:
            return cast(tuple[Any, ...], reference(self))
        raise TypeError(
            "a Chan crosses to another process only over a link: in a process "
            "task's arguments, or inside a value sent to another process"
        )

    # The internals below, with _lock, _queue() and _receivers, are also used
    # by home.py and select.py: a call from another process, or a select's
    # case, parks there as one more Waiter.
    # It relies on _put() and _take() completing at once or reporting that the
    # caller has to wait, on a Waiter being settled once under _lock, and on
    # _leave() ending a pending waiter without giving a handed value back.

    def _put(self, value: T) -> bool:
        """Hand over or buffer *value*; False if the sender has to wait."""
        if self._closed:
            raise ClosedError("send on a closed channel")
        receiver = self._receivers.first()
        if receiver is not None:
            self._hand(receiver, value, self._number())
            return True
        buffer = self._buffer
        if self._capacity is None or len(buffer) < self._capacity:
            if buffer is _UNUSED:
                buffer = self._buffer = deque()
            buffer.append((self._number(), value))
            return True
        return False

    def _take(self) -> tuple[bool, Any, int]:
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
            if self._capacity is not None and len(self._buffer) < self._capacity:
                sender = self._senders.first()
                if sender is not None:
                    self._buffer.append((self._number(), sender.value))
                    sender.settle(Outcome.DONE)
            return True, value, seq
        sender = self._senders.first()
        if sender is not None:
            sender.settle(Outcome.DONE)
            return True, sender.value, self._number()
        # Drained: closed, empty, and nothing in flight that may come back
        if self._closed and not self._inflight:
            raise ClosedError("receive on a closed channel")
        return False, None, 0

    def _number(self) -> int:
        """The number of the value being put, in the send order."""
        self._sent += 1
        return self._sent

    def _queue(self, sending: bool) -> Waiters:
        """The queue of waiting senders, or receivers, made on first use."""
        if sending:
            if self._senders is _NO_WAITERS:
                self._senders = Waiters()
            return self._senders
        if self._receivers is _NO_WAITERS:
            self._receivers = Waiters()
        return self._receivers

    def _returned(self) -> deque[tuple[int, T]]:
        """The values given back, made on first use."""
        if self._given_back is _UNUSED:
            self._given_back = deque()
        return self._given_back

    def _block(
        self,
        waiter: ThreadWaiter,
        queue: Waiters,
        timeout: float | None,
        stop: StopLike | None,
    ) -> Any:
        """Block until *waiter* is settled; its value, or its error raised."""
        leave = functools.partial(self._end_wait, waiter, queue)
        park(waiter, leave, timeout, stop)
        return _result(waiter)

    async def _await(
        self,
        waiter: LoopWaiter,
        queue: Waiters,
        timeout: float | None,
        stop: StopLike | None,
    ) -> Any:
        """Await until *waiter* is settled; its value, or its error raised."""
        leave = functools.partial(self._end_wait, waiter, queue)
        await apark(waiter, leave, timeout, stop)
        return _result(waiter)

    def _end_wait(self, waiter: Waiter, queue: Waiters, outcome: Outcome) -> None:
        """_leave(), for the caller's own wait: GONE, it left on an exception,
        and a value handed to it goes back."""
        with self._lock:
            handed = waiter.outcome is Outcome.DONE and queue is self._receivers
            if outcome is Outcome.GONE and handed:
                self._return(waiter.value, waiter.seq)
            else:
                queue.leave(waiter, outcome)

    def _leave(self, waiter: Waiter, queue: Waiters, outcome: Outcome) -> None:
        """End *waiter*'s wait with *outcome*, unless it is settled already."""
        with self._lock:
            queue.leave(waiter, outcome)

    def _return(self, value: Any, seq: int) -> None:
        """Put *value* back, to be received at *seq* in the send order."""
        self._inflight -= 1
        receiver = self._receivers.first()
        if receiver is not None:
            # Receivers wait only while nothing is given back: it is next
            self._hand(receiver, value, seq)
        else:
            at = bisect.bisect_right(self._given_back, seq, key=lambda e: e[0])
            self._returned().insert(at, (seq, value))

    def _hand(self, receiver: Waiter, value: Any, seq: int) -> None:
        """Hand *value* to *receiver*: in flight until kept or given back."""
        self._inflight += 1
        receiver.value = value
        receiver.seq = seq
        receiver.settle(Outcome.DONE)
        if receiver.stays:
            self._receivers.append(receiver)
            self._kept_locked()

    def _feed(self, follower: Waiter) -> Callable[[], None]:
        """Hand *follower*, a waiter that stays, every value from here on: it
        is settled DONE with each, and CLOSED once the channel is closed and
        drained. Returns what ends that."""
        with self._lock:
            queue = self._queue(sending=False)
            try:
                while (taken := self._take())[0]:
                    follower.value = taken[1]
                    follower.settle(Outcome.DONE)
                queue.append(follower)
            except ClosedError:
                follower.settle(Outcome.CLOSED)
        return functools.partial(self._leave, follower, queue, Outcome.GONE)

    def _kept(self) -> None:
        """A receiver kept the value handed to it while it waited."""
        with self._lock:
            self._kept_locked()

    def _kept_locked(self) -> None:
        """_kept(), for a caller that holds the lock."""
        self._inflight -= 1
        if self._closed and not self._inflight and not self._given_back:
            self._receivers.settle_all(Outcome.CLOSED)


# The start of a process task's child under way on this thread, if any: its
# `reference(chan)` gives the reduction of a Chan in the arguments
_starting = threading.local()

_LOCAL_ONLY = (
    "a Chan(n, process=False) stays in the process that made it; leave out "
    "process=False to hand it to a process task"
)


class Pickled(NamedTuple):
    """A value pickled once, its channels apart: sent to another process, the
    bytes go as they are and each channel as itself, over the link."""

    data: bytes
    chans: tuple[Chan[Any], ...]


def _pickled(value: Any) -> Pickled:
    """*value* pickled, each channel in it kept apart; TypeError for a channel
    that stays in its process, and what pickling raises for the rest."""
    refs: list[Chan[Any]] = []
    buffer = io.BytesIO()
    _Copier(buffer, refs).dump(value)
    return Pickled(buffer.getvalue(), tuple(refs))


def _unpickled(pickled: Pickled) -> Any:
    """The value _pickled() pickled, its channels back in their places."""
    return _Restorer(io.BytesIO(pickled.data), list(pickled.chans)).load()


def _copied(value: Any) -> Any:
    """A pickled-and-unpickled copy of *value*, its channels kept as themselves."""
    return _unpickled(_pickled(value))


class _Copier(pickle.Pickler):
    """Pickles a value for _copied(), each channel as its index in *refs*."""

    def __init__(self, file: io.BytesIO, refs: list[Chan[Any]]) -> None:
        """Pickle into *file*, the channels found appended to *refs*."""
        super().__init__(file, pickle.HIGHEST_PROTOCOL)
        self._refs = refs

    def persistent_id(self, obj: Any) -> int | None:
        """A channel's index in refs; None, pickled as usual, for the rest."""
        if not isinstance(obj, Chan):
            return None
        if not obj._process:
            raise TypeError(_LOCAL_ONLY)
        self._refs.append(obj)
        return len(self._refs) - 1


class _Restorer(pickle.Unpickler):
    """Unpickles what _Copier pickled, each channel back from *refs*."""

    def __init__(self, file: io.BytesIO, refs: list[Chan[Any]]) -> None:
        """Unpickle from *file*, the channels taken from *refs*."""
        super().__init__(file)
        self._refs = refs

    def persistent_load(self, pid: Any) -> Chan[Any]:
        """The channel at index *pid*."""
        return self._refs[int(pid)]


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

    def insert(self, i: int, x: Any) -> NoReturn:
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


def _check_valid(timeout: float | None) -> None:
    """Raise ValueError for a negative *timeout*."""
    if timeout is not None and timeout < 0:
        raise ValueError(f"timeout must be 0 or more, or None, not {timeout}")


def _check_timeout(timeout: float | None) -> None:
    """Raise TimeoutError when *timeout* is 0: the caller would have to wait."""
    if timeout == 0:
        raise TimeoutError("channel not ready")


def _check_may_wait(timeout: float | None, call: str) -> None:
    """Refuse a negative *timeout*, and a call that may block an event loop
    or the runtime's I/O thread."""
    _check_valid(timeout)
    if timeout == 0:
        return
    check_off_io(f"{call}()")
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            f"{call}() may block the event loop; await a{call}(), or pass timeout=0"
        )


def _result(waiter: Waiter) -> Any:
    """The value *waiter* was handed; raises the error of how its wait ended."""
    outcome = waiter.outcome
    if outcome is Outcome.DONE:
        return waiter.value
    if outcome is Outcome.CLOSED:
        raise ClosedError("channel closed")
    if outcome is Outcome.STOPPED:
        raise StoppedError("stopped while waiting")
    raise TimeoutError("channel not ready")


def _not_sent(error: BaseException) -> tuple[None, RuntimeError]:
    """The answer that says why one could not cross: *error*, which may be
    user code's and fail to print."""
    return None, RuntimeError(f"the answer could not be sent: {describe(error)}")


class _UnsendableError(Exception):
    """A value _offer() could not pickle: its *error*, whatever its type, told
    apart from the Chan's own TimeoutError and ClosedError."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


class _AnswerChan(Chan[tuple[Any, BaseException | None]]):
    """A Reply's Chan: an answer lost on its way here answers with why, whether
    or not the answerer's process is still there."""

    __slots__ = ()

    def _undeliverable(self, error: BaseException) -> None:
        """Answer with _not_sent(*error*), unless answered or closed already."""
        answer = _not_sent(error)
        answer[1].__cause__ = error  # stays in this process: kept as is
        with contextlib.suppress(ClosedError, TimeoutError):
            self.send(answer, timeout=0)


class _KeepingChan(Chan[T]):
    """A Chan that keeps the first value sent for good: a receive gives that
    value and leaves it there, for any number of receivers, and a later send
    is dropped. What a Promise is settled and read through.

    For send, receive and a select()'s receive: iterating it would never end,
    and close() is ignored."""

    __slots__ = ("_held",)

    def __init__(self) -> None:
        """A channel holding no value yet."""
        super().__init__(1)
        # The value kept, with its number in the send order; the buffer, a
        # queue, is never used
        self._held: tuple[int, T] | None = None

    def __len__(self) -> int:
        """1 once a value is kept, else 0."""
        with self._lock:
            return 0 if self._held is None else 1

    def _put(self, value: T) -> bool:
        """Keep *value* and hand it to every waiting receiver, unless one is
        kept already; never has the sender wait."""
        if self._held is None:
            seq = self._number()
            self._held = (seq, value)
            while (receiver := self._receivers.first()) is not None:
                self._hand(receiver, value, seq)
        return True

    def _take(self) -> tuple[bool, Any, int]:
        """(True, the value kept, 1), or (False, None, 0) to wait."""
        if self._held is not None:
            seq, value = self._held
            return True, value, seq
        return False, None, 0

    def _return(self, value: Any, seq: int) -> None:
        """A receiver left without the value handed to it, which is kept here."""
        self._inflight -= 1

    def close(self) -> None:
        """Ignored: it is never closed, so the value kept stays readable."""


class Reply(Generic[T]):
    """The one answer to one request: the caller sends it with the request and
    waits on it; whoever handles the request answers it once, never waiting.
    Chan.call() sends a request with one and waits for its answer.

    Sent into a process task, it crosses as the Chan it holds does: answered
    there, the answer goes back without the answerer waiting for the caller's
    process. Correlator is for a transport that cannot carry a Chan.

    Example:
        size = requests.call(Size, timeout=5)
        # where the requests are handled:
        request = requests.recv()
        request.reply.answer(len(store))
    """

    __slots__ = ("_chan", "_answered", "_outcome")

    def __init__(self) -> None:
        self._chan: Chan[tuple[Any, BaseException | None]] = _AnswerChan(1)
        self._answered = False  # in this process: a copy elsewhere has its own
        self._outcome: tuple[Any, BaseException | None] = _UNSET  # once waited for

    def answer(self, value: T) -> None:
        """Answer with *value*; never waits. RuntimeError if this reply was
        answered already, through this copy, or through another in this process
        while the caller has yet to take that answer. One through a copy in
        another process, or once the caller has its answer, is dropped."""
        self._give(value, None)

    def fail(self, error: BaseException) -> None:
        """Answer with *error*, for wait() to raise; never waits. Refused or
        dropped as a second answer() is."""
        self._give(None, error)

    def wait(self, timeout: float | None = None, *, stop: StopLike | None = None) -> T:
        """Wait up to *timeout* seconds for the answer; a later call, or one
        waiting meanwhile on this reply, gives the same.

        Raises:
            BaseException: The error the request was failed with.
            TimeoutError: If no answer came in time; one may still come.
            StoppedError: If *stop* is set meanwhile.
            RuntimeError: On an event loop's thread, unless *timeout* is 0 or
                the answer came already, in this process: ``await reply`` is
                for there.
        """
        if self._outcome is _UNSET:
            _check_valid(timeout)
            self._outcome = self._received(timeout, stop)
            self._chan.close()  # a later answer, from another copy, is dropped
        return self._unpack()

    def _received(
        self, timeout: float | None, stop: StopLike | None
    ) -> tuple[Any, BaseException | None]:
        """The answer, waited for up to *timeout*; on an event loop's thread,
        only one that is there already."""
        try:
            if timeout == 0 or asyncio._get_running_loop() is None:
                return self._chan.recv(timeout, stop=stop)
            try:
                return self._chan.recv(0)
            except TimeoutError:
                raise RuntimeError(
                    "wait() may block the event loop; await the reply, or pass timeout=0"
                ) from None
        except ClosedError:
            return self._taken()

    def __await__(self) -> Generator[Any, None, T]:
        """``await reply``: wait(), on any event loop; asyncio.wait_for bounds it."""
        return self._awaited(None).__await__()

    async def _awaited(self, timeout: float | None, stop: StopLike | None = None) -> T:
        """wait(), awaiting the answer up to *timeout* seconds."""
        if self._outcome is _UNSET:
            try:
                self._outcome = await self._chan.arecv(timeout, stop=stop)
            except ClosedError:
                self._outcome = self._taken()
            self._chan.close()  # a later answer, from another copy, is dropped
        return self._unpack()

    def _taken(self) -> tuple[Any, BaseException | None]:
        """The answer another wait on this reply took, closing its Chan before
        this one's receive ended; ClosedError if none did."""
        # The wait that took it set _outcome before it closed the Chan
        if self._outcome is _UNSET:
            raise ClosedError("channel closed")
        return self._outcome

    def __reduce__(self) -> tuple[Any, ...]:
        """Its Chan alone crosses: a copy starts unanswered and unwaited."""
        return (_rebuilt, (self._chan,))

    def _give(self, value: Any, error: BaseException | None) -> None:
        """Send the answer once; one to a caller that has gone is dropped."""
        fork.check()  # _ANSWERING may be held there for good
        with _ANSWERING:  # two threads: one sets it, the other is refused
            if self._answered:
                raise RuntimeError("the reply has an answer already")
            self._answered = True
        try:
            # One lost on its way to the caller's process is answered there, by
            # _AnswerChan
            self._chan._offer((value, error))
        except _UnsendableError as e:  # it does not pickle, to cross to the caller
            with contextlib.suppress(ClosedError):  # the caller has gone meanwhile
                self._chan._offer(_not_sent(e.error))
        except ClosedError:
            return
        except TimeoutError:  # full: another thread answered meanwhile
            raise RuntimeError("the reply has an answer already") from None

    def _unpack(self) -> T:
        """The answer's value, or raise its error."""
        value, error = self._outcome
        if error is not None:
            raise error
        return cast(T, value)


def _rebuilt(chan: Chan[tuple[Any, BaseException | None]]) -> Reply[Any]:
    """A Reply on *chan*, as one crosses into another process."""
    reply: Reply[Any] = Reply.__new__(Reply)
    reply._chan = chan
    reply._answered = False
    reply._outcome = _UNSET
    return reply
