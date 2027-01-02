# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chan: a one-way FIFO channel between tasks, on threads or on the loop."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import io
import pickle
import threading
from collections.abc import Callable, Generator
from typing import Any, ClassVar, Generic, NamedTuple, TypeVar, cast

from ...stop import StopLike
from . import fork
from .deadline import check_valid, deadline_in, time_left
from .errors import ClosedError, StoppedError
from .link import describe
from .state import KeepingState, State
from .waiter import (
    LoopWaiter,
    OnEnd,
    Outcome,
    ThreadWaiter,
    Unwaited,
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

    __slots__ = ("_process", "_lock", "_state")

    # What makes its state: a subclass may keep its values another way
    _state_type: ClassVar[type[State[Any]]] = State

    def __init__(self, capacity: int | None, *, process: bool = True) -> None:
        """A channel buffering up to *capacity* values; None for no bound."""
        if capacity is not None and capacity < 0:
            raise ValueError(f"capacity must be 0 or more, or None, not {capacity}")
        self._process = process
        # Guards _state: home.py and select.py take it too, to park a call
        # from another process, or a select's case, there as one more Waiter
        self._lock = threading.Lock()
        self._state: State[T] = self._state_type(capacity)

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
        state = self._state
        if state.capacity is None:
            check_valid(timeout)  # Never waits: allowed on the loop as well
        else:
            _check_may_wait(timeout, "send")
        with self._lock:
            if state.put(value):
                return
            _check_timeout(timeout)
            waiter = ThreadWaiter(value)
            queue = state.queue(sending=True)
            queue.append(waiter)
        self._block(waiter, queue, timeout, stop)

    def post(self, value: T) -> None:
        """Send *value* on an unbounded channel without waiting, from any thread
        or event loop. On a channel of another process the send is not
        answered: a value its home drops, closed or unable to unpickle it, is
        not reported.

        Raises:
            TypeError: If the channel is bounded.
            ClosedError: If the channel is closed; on a proxy, once its link
                is seen to have ended.
            Exception: On a proxy, as pickle.dumps() for *value*.
        """
        if self._bounded():
            raise TypeError("post() is for an unbounded Chan; this one has a capacity")
        self._post(value)

    def _post(self, value: T) -> None:
        """post(), its channel unbounded: here, send()."""
        self.send(value)

    def flush(self) -> None:
        """On a channel of another process, wait until what this process posted
        there is written to the link: it arrives though this process then dies.
        Waits on an event loop's thread too, which it blocks. Else does nothing.

        Raises:
            ClosedError: On a proxy, if its link ended first.
        """

    def _bounded(self) -> bool:
        """True if the channel has a capacity, 0 included."""
        return self._state.capacity is not None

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
        state = self._state
        with self._lock:
            ready, value, _ = state.take()
            if ready:
                return cast(T, value)
            _check_timeout(timeout)
            waiter = ThreadWaiter()
            queue = state.queue(sending=False)
            queue.append(waiter)
        return cast(T, self._block(waiter, queue, timeout, stop))

    async def asend(
        self, value: T, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> None:
        """Send *value*, awaiting up to *timeout* seconds for room. Raises as
        send(), except RuntimeError. Cancelled, it may have sent *value*."""
        check_valid(timeout)
        state = self._state
        with self._lock:
            if state.put(value):
                return
            _check_timeout(timeout)
            waiter = LoopWaiter(asyncio.get_running_loop(), value)
            queue = state.queue(sending=True)
            queue.append(waiter)
        await self._await(waiter, queue, timeout, stop)

    async def arecv(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> T:
        """Receive the next value, awaiting up to *timeout* seconds for one.
        Raises as recv(), except RuntimeError."""
        check_valid(timeout)
        state = self._state
        with self._lock:
            ready, value, _ = state.take()
            if ready:
                return cast(T, value)
            _check_timeout(timeout)
            waiter = LoopWaiter(asyncio.get_running_loop())
            queue = state.queue(sending=False)
            queue.append(waiter)
        return cast(T, await self._await(waiter, queue, timeout, stop))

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
        deadline = deadline_in(timeout)
        request = make(reply)  # its time counts against the timeout too
        self.send(request, time_left(deadline), stop=stop)
        return reply.wait(time_left(deadline), stop=stop)

    async def acall(
        self,
        make: Callable[[Reply[R]], T],
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> R:
        """call(), on any event loop, which runs meanwhile; raises as call().
        Cancelled, it may have sent the request."""
        check_valid(timeout)
        reply: Reply[R] = Reply()
        deadline = deadline_in(timeout)
        request = make(reply)
        await self.asend(request, time_left(deadline), stop=stop)
        return await reply._awaited(time_left(deadline), stop)

    def _offer(self, value: T) -> None:
        """Send *value* without waiting, from any thread or loop: TimeoutError if
        there is no room, ClosedError if closed. A proxy posts it instead, and
        raises _UnsendableError if it does not pickle. For a bounded Chan of
        this package's own (a Promise's, a Reply's), which post() refuses."""
        self.send(value, timeout=0)

    def _start_send(self, value: T, ended: OnEnd) -> Callable[[], None]:
        """Send *value* without waiting, now or once there is room. *ended* is
        called once that has ended, under a lock: it must not wait. Returns what
        takes a value not sent yet back, which ends it too.

        Raises:
            ClosedError: If the channel, or on a proxy its link, is closed.
            Exception: On a proxy, as pickle.dumps() for *value*.
        """
        waiter = Unwaited(lambda: ended(_why_unsent(waiter)), value)
        with self._lock:
            queue = self._state.queue(sending=True)
            if self._state.put(value):
                waiter.settle(Outcome.DONE)
            else:
                queue.append(waiter)
        return functools.partial(self._leave, waiter, queue, Outcome.GONE)

    def _undeliverable(self, error: BaseException) -> None:
        """A value sent here from another process was lost on its way: *error*.
        Its sender is told; nothing more here. Runs on rt-io: must not wait."""

    def close(self) -> None:
        """Close the channel; idempotent.

        Waiting senders raise ClosedError, their values not delivered;
        receivers do once the channel is drained.
        """
        with self._lock:
            self._state.close()

    def __len__(self) -> int:
        """The values buffered, not counting those of senders still waiting."""
        with self._lock:
            return self._state.buffered()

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

    # home.py and select.py use _lock, _state and _leave() too. They
    # rely on a Waiter being settled once under _lock, and on _leave() ending
    # a pending waiter without giving a handed value back.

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
            state = self._state
            handed = waiter.outcome is Outcome.DONE and queue is state.receivers
            if outcome is Outcome.GONE and handed:
                state.give_back(waiter.value, waiter.seq)
            else:
                queue.leave(waiter, outcome)

    def _leave(self, waiter: Waiter, queue: Waiters, outcome: Outcome) -> None:
        """End *waiter*'s wait with *outcome*, unless it is settled already."""
        with self._lock:
            queue.leave(waiter, outcome)

    def _feed(self, follower: Waiter) -> Callable[[], None]:
        """Hand *follower*, a waiter that stays, every value from here on: it
        is settled DONE with each, and CLOSED once the channel is closed and
        drained. Returns what ends that."""
        with self._lock:
            queue = self._state.queue(sending=False)
            try:
                while (taken := self._state.take())[0]:
                    follower.value = taken[1]
                    follower.settle(Outcome.DONE)
                queue.append(follower)
            except ClosedError:
                follower.settle(Outcome.CLOSED)
        return functools.partial(self._leave, follower, queue, Outcome.GONE)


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


def pickled(value: Any) -> Pickled:
    """*value* pickled, each channel in it kept apart; TypeError for a channel
    that stays in its process, and what pickling raises for the rest."""
    refs: list[Chan[Any]] = []
    buffer = io.BytesIO()
    _Copier(buffer, refs).dump(value)
    return Pickled(buffer.getvalue(), tuple(refs))


def unpickled(kept: Pickled) -> Any:
    """The value pickled() pickled as *kept*, its channels back in their places."""
    return _Restorer(io.BytesIO(kept.data), list(kept.chans)).load()


def copied(value: Any) -> Any:
    """A pickled-and-unpickled copy of *value*, its channels kept as themselves."""
    return unpickled(pickled(value))


class _Copier(pickle.Pickler):
    """Pickles a value for copied(), each channel as its index in *refs*."""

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


def _check_timeout(timeout: float | None) -> None:
    """Raise TimeoutError when *timeout* is 0: the caller would have to wait."""
    if timeout == 0:
        raise TimeoutError("channel not ready")


def _check_may_wait(timeout: float | None, call: str) -> None:
    """Refuse a negative *timeout*, and a call that may block an event loop
    or the runtime's I/O thread."""
    check_valid(timeout)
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


def _why_unsent(waiter: Waiter) -> BaseException | None:
    """Why a sender's *waiter* could not send; None if it did, or was taken back."""
    return ClosedError("channel closed") if waiter.outcome is Outcome.CLOSED else None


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

    __slots__ = ()

    _state_type = KeepingState

    def __init__(self) -> None:
        """A channel holding no value yet."""
        super().__init__(1)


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
            check_valid(timeout)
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


def follow(chan: Chan[T], on_value: Callable[[T], None]) -> Callable[[], None]:
    """Call *on_value* with every value *chan* receives from here on, under its
    lock: quick, taking no lock and never raising. Returns what ends that."""
    return chan._feed(_Following(on_value))


class _Following(Waiter):
    """follow()'s receiver: it stays, handing on each value."""

    __slots__ = ("_on_value",)

    stays = True

    def __init__(self, on_value: Callable[[Any], None]) -> None:
        """The receiver handing each value to *on_value*."""
        super().__init__()
        self._on_value = on_value

    def settle(self, outcome: Outcome) -> None:
        """Hand a value on and stay pending, for the next one; or end."""
        if outcome is Outcome.DONE:
            self._on_value(self.value)
            return
        self.outcome = outcome

    def wake(self) -> None:
        """Nothing waits on it."""
