# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""One process's end of a link, open: the objects it homes for the other
side, and the calls it makes on objects homed there.

The endpoint has no thread of its own: rt-io (io.py) handles the other
side's frames in order, and sends this side's. A thread's frames leave in the
order it made them; one that waits for its Result writes its Call itself when
nothing of this side is queued ahead of it."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import queue
import threading
from collections.abc import Callable
from typing import Any, Protocol

from ...log import Logger
from .codec import LinkCodec
from .errors import ClosedError, StoppedError
from .home import Home
from .io import IO, Conn
from .link import (
    Call,
    Cancel,
    Control,
    Frame,
    LinkEnd,
    Release,
    Result,
    Return,
    describe,
    pack,
    posted,
    unpack,
)
from .pending import Decoded, Pending
from .waiter import (
    LoopWaiter,
    Outcome,
    StopLike,
    ThreadWaiter,
    Waiter,
    apark,
    check_off_io,
    is_brief,
    on_io,
    park,
)


class Controls(Protocol):
    """The receiver of a link's control frames, which are its own to define
    and to check; both calls run on rt-io."""

    def control(self, frame: object) -> None:
        """A frame the other side sent with send_control(), as it was sent."""

    def link_ended(self) -> None:
        """The link ended: the other side's frames handled, or this side closed."""


class Endpoint:
    """This process's end of one link: the Home of the objects it hands
    across, and the calls on objects homed on the other side."""

    def __init__(self, lg: Logger, io: IO, end: LinkEnd, controls: Controls) -> None:
        """Open *end* on *io*; ClosedError, and *end* closed, if *io* is stopped."""
        self._lg = lg
        self._io = io
        self._controls = controls
        # Every frame this side sends, the home's Results too, in the order
        # posted, and the Event of each flush() among them. Never blocks, and
        # put() is safe from a finalizer at any point (a proxy's Release)
        self._outbox: queue.SimpleQueue[Frame | threading.Event] = queue.SimpleQueue()
        # A drain of the outbox is queued on rt-io, and rt-io is in one; read
        # and set without a lock (_post() takes none): see _post(), _write()
        self._draining = self._sending = False
        self._codec = LinkCodec(self)  # Chans in payloads as references
        self.home = Home(self._lg, io, self._answer, self._codec)
        # Guards _pending, _flushes and _closed. Held as a waiter is settled,
        # which may take a lock of its own (a Latest's, a Relays'), never as
        # one is held
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: dict[int, Pending] = {}
        self._flushes: set[threading.Event] = set()  # flush() calls waiting
        self._closed = False
        # Set once this side ended: a frame posted or queued later goes nowhere
        self._ended = False
        try:
            self._conn = end.open(io, self._on_frame, self._on_close)
        except BaseException:
            self.home.close()
            raise

    def proxy(self, object_id: int, bounded: bool) -> Any:
        """The proxy of *object_id*, homed on the other side: one per object,
        a Chan with a capacity if *bounded*."""
        return self._codec._proxy(object_id, bounded)

    def encode(self, value: Any) -> bytes:
        """*value* as bytes for the other side, its Chans as references; raises
        as pickle.dumps(), and TypeError for a Chan that cannot cross."""
        return self._codec.encode(value)

    def encode_handed(self, value: Any) -> tuple[bytes, tuple[int, ...]]:
        """encode(), and the ids of the Chans it handed over, for unsent()."""
        return self._codec.encode_handed(value)

    def unsent(self, handed: tuple[int, ...]) -> None:
        """What encode_handed() made was never sent: release what it handed."""
        for object_id in handed:
            self.home.release(object_id, 1)

    def decode(self, data: bytes) -> Any:
        """The value the other side's encode() made *data* of; from any thread."""
        return self._codec.decode(data)

    def call(
        self,
        object_id: int,
        op: str,
        args: tuple[Any, ...],
        timeout: float | None,
        stop: StopLike | None = None,
    ) -> Any:
        """Run *op* with *args* on *object_id* at its home, and return its value.

        Raises:
            ClosedError: If the link is closed, or the call raised it there.
            StoppedError: If *stop* was set while the call waited.
            Exception: As *op* raised it at the home, or the codec's.
        """
        # Before the call is posted: refused once it is, it may still run there
        check_off_io(f"a channel's {op}() in another process")
        waiter = ThreadWaiter()
        pending = self._start(object_id, op, args, timeout, waiter)
        leave = functools.partial(self._leave, pending)
        park(waiter, leave, None, stop, answered=_answered_soon(op, timeout))
        if waiter.outcome is Outcome.PENDING:  # stopped: its Cancel is answered
            park(waiter, leave, None, None, answered=True)
        return self._kept(pending)

    async def acall(
        self,
        object_id: int,
        op: str,
        args: tuple[Any, ...],
        timeout: float | None,
        stop: StopLike | None = None,
    ) -> Any:
        """call(), awaited on the loop; a cancelled call is abandoned."""
        waiter = LoopWaiter(asyncio.get_running_loop())
        pending = self._start(object_id, op, args, timeout, waiter)
        leave = functools.partial(self._leave, pending)
        await apark(waiter, leave, None, stop, answered=_answered_soon(op, timeout))
        if waiter.outcome is Outcome.PENDING:  # stopped: its Cancel is answered
            waiter.rearm()
            await apark(waiter, leave, None, None, answered=True)
        return self._kept(pending)  # no await before: no cancel between

    def watch(self, object_id: int, follower: Waiter) -> Callable[[], None]:
        """Hand *follower*, a waiter that stays, every value *object_id* has
        from here on: it is settled DONE with each, on rt-io, and CLOSED once
        the Chan is drained or the link ends, or FAILED at a value that cannot
        cross. Returns what ends that.

        Raises:
            ClosedError: If the link is closed.
        """
        pending = self._start(object_id, "recv", (), None, follower)
        return functools.partial(self.abandon, pending)

    def post(self, object_id: int, op: str, args: tuple[Any, ...]) -> bool:
        """call() without waiting for the Result; False, and nothing posted,
        once the link is closed."""
        data, handed = self._codec.encode_handed(args)
        # Without the lock: a garbage collection may call this as its thread
        # holds it. next() is atomic
        if self._closed:
            self.unsent(handed)  # the Chans of *args* were registered for nothing
            return False
        call_id = -next(self._ids)  # below zero: posted(), it has no Result
        self._post(Call(call_id, object_id, op, data, None))
        return True

    def send_control(self, frame: object) -> None:
        """Post *frame*, picklable, to the other side's controls, in order;
        never waits, takes no lock."""
        self._post(Control(frame))

    def release(self, object_id: int, count: int) -> None:
        """Post a Release of *count* handings over of *object_id*; takes no lock."""
        self._post(Release(object_id, count))

    def flush(self) -> bool:
        """Wait, off rt-io, until the frames this side posted so far are
        written to the link; False if it closed first."""
        if self._io.on_thread():
            raise RuntimeError("flush() would wait on the IO thread")
        written = threading.Event()
        with self._lock:
            if self._closed:
                return False
            self._flushes.add(written)
        self._post(written)
        written.wait()
        with self._lock:
            if written not in self._flushes:  # the close took it
                return False
            self._flushes.discard(written)
        return self._conn.flush()

    def close(self) -> None:
        """End this side now: frames not written are dropped, and waiting
        calls raise ClosedError; never waits, idempotent."""
        self._end()

    def _end(self) -> None:
        """Fail the waiting calls, close the home, and close the link now."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
            flushes, self._flushes = self._flushes, set()
            for call in pending:
                call.answer = Decoded(error=ClosedError("link closed"))
                if not call.abandoned:
                    stays = call.waiter.stays
                    call.waiter.settle(Outcome.CLOSED if stays else Outcome.DONE)
        self.home.close()
        self._ended = True
        self._conn.close()
        for written in flushes:
            written.set()
        self._io.call_soon(self._drain)  # drops what is still queued

    def _start(
        self,
        object_id: int,
        op: str,
        args: tuple[Any, ...],
        timeout: float | None,
        waiter: Waiter,
    ) -> Pending:
        """Post the Call; its pending call. ClosedError if closed."""
        pending = Pending(object_id, op, waiter)
        self.begin(pending, args, timeout)
        return pending

    def begin(
        self, pending: Pending, args: tuple[Any, ...], timeout: float | None
    ) -> None:
        """Post the Call of *pending*, whose waiter is woken once it is answered;
        ClosedError if closed."""
        # Here: what cannot cross fails here
        data, handed = self._codec.encode_handed(args)
        with self._lock:
            closed = self._closed
            if not closed:
                self._number(pending)
        if closed:  # released outside the lock: the home takes its own
            self.unsent(handed)  # the Chans of *args* were registered for nothing
            raise ClosedError("link closed")
        call = Call(pending.call_id, pending.object_id, pending.op, data, timeout)
        if not self._write(call):
            self._post(call)

    def _write(self, call: Call) -> bool:
        """Write *call* from this thread, if no frame of this side waits to be
        sent ahead of it: a thread's frames keep their order. False if not."""
        if self._ended or self._draining or self._sending or not self._outbox.empty():
            return False
        return self._conn.send_now(pack(call))

    def _number(self, pending: Pending) -> None:
        """Give *pending* the id of its next Call; under the lock."""
        pending.call_id = next(self._ids)
        self._pending[pending.call_id] = pending

    def _leave(self, pending: Pending, outcome: Outcome) -> None:
        """End the caller's wait: at once as GONE, and as STOPPED by the Result
        of the Cancel posted. The home times the call: never TIMEOUT."""
        if outcome is Outcome.GONE:
            self.abandon(pending)
        else:
            self.cancel(pending)

    def cancel(self, pending: Pending) -> None:
        """Post a Cancel of *pending*, once; its Result still comes."""
        with self._lock:
            waiting = self._pending.get(pending.call_id) is pending
            if not waiting or pending.stopped:
                return
            pending.stopped = True
        self._post(Cancel(pending.call_id))

    def abandon(self, pending: Pending) -> None:
        """The caller of *pending* left: cancel the call, or give its value back."""
        with self._lock:
            waiting = self._pending.get(pending.call_id) is pending
            if waiting:
                pending.abandoned = True
        if not waiting:  # answered before the caller left
            self._give_back(pending, pending.answer)
        elif not pending.stopped:  # else a stop's Cancel is on its way
            self._post(Cancel(pending.call_id))

    def _kept(self, pending: Pending) -> Any:
        """The outcome of *pending* for its caller, as _outcome()."""
        return _outcome(pending.answer)

    def _decoded(self, result: Result) -> Decoded:
        """*result* decoded; a payload that cannot be is its caller's error, and
        logged if it was a value, lost by that."""
        if result.cancelled:
            return Decoded(cancelled=True)
        if result.error is not None:
            try:
                error = self._codec.decode(result.error)
            except Exception as e:
                error = RuntimeError(
                    f"error at the home cannot be decoded here: {describe(e)}"
                )
                error.__cause__ = e
            return Decoded(error=error)
        try:
            value = self._codec.decode(result.value)
        except Exception as e:
            self._lg.error(
                "value from another process cannot be decoded", extra={"exception": e}
            )
            return Decoded(error=e)
        return Decoded(value, received=True, seq=result.seq)

    def _settle(self, result: Result) -> None:
        """Hand *result* to its caller, or give its value back if the caller left."""
        answer = self._decoded(result)
        with self._lock:
            pending = self._pending.pop(result.call_id, None)
            if pending is None:
                return
            if not pending.abandoned:
                if pending.waiter.stays:
                    self._feed(pending, answer)
                else:
                    pending.answer = answer
                    pending.waiter.settle(Outcome.DONE)  # wakes, waits for nothing
                return
        self._give_back(pending, answer)

    def _feed(self, pending: Pending, answer: Decoded) -> None:
        """Hand the value of *answer* to a follower and receive the next one for
        it, or end it: closed, or with the error; under the lock."""
        if not answer.received:
            closed = isinstance(answer.error, ClosedError)
            pending.waiter.value = answer.error
            pending.waiter.settle(Outcome.CLOSED if closed else Outcome.FAILED)
            return
        pending.waiter.value = answer.value
        pending.waiter.settle(Outcome.DONE)
        self._number(pending)
        data = self._codec.encode(())
        self._post(Call(pending.call_id, pending.object_id, "recv", data, None))

    def _give_back(self, pending: Pending, answer: Decoded) -> None:
        """Return the value of *answer*, if *pending* received one, to the home."""
        if pending.op == "recv" and answer.received:
            self.give_back(pending.object_id, answer.value, answer.seq)

    def give_back(self, object_id: int, value: Any, seq: int) -> None:
        """Return *value*, received from *object_id*, to its home at *seq*;
        one that cannot be encoded again is logged."""
        try:
            data = self._codec.encode(value)
        except Exception as e:
            self._lg.warning(
                "given-back value dropped: cannot be encoded again",
                extra={"object_id": object_id, "exception": e},
            )
            return
        self._post(Return(object_id, data, seq))

    def _answer(self, result: Result) -> None:
        """Post the home's *result*, unless its call was posted: no one waits
        for that one."""
        if not posted(result.call_id):
            self._post(result)

    def _post(self, frame: Frame | threading.Event) -> None:
        """Queue *frame*, or a flush()'s Event, for rt-io; never waits, never
        raises, takes no lock."""
        if self._ended:
            return
        self._outbox.put(frame)
        if not self._draining:
            self._draining = True
            self._io.call_soon(self._drain)

    @on_io
    def _drain(self) -> None:
        """rt-io: send the frames queued so far, and set each flush()'s Event
        once those before it are; once ended, drop them."""
        self._sending = True  # before _draining is cleared: see _write()
        self._draining = False
        try:
            for _ in range(self._outbox.qsize()):
                frame = self._outbox.get_nowait()
                if isinstance(frame, threading.Event):
                    frame.set()  # what it waits for is with the link now
                elif not self._ended:
                    self._send(frame)
                del frame  # not kept, with its payload, until the next one
        except Exception:
            if not self._outbox.empty() and not self._draining:
                self._draining = True
                self._io.call_soon(self._drain)
            raise
        finally:
            self._sending = False

    @on_io
    def _send(self, frame: Frame) -> None:
        """rt-io: put *frame* on the link; dropped if the link is gone."""
        if isinstance(frame, Result):
            frame = self.home.ready(frame)
        with contextlib.suppress(ClosedError):
            self._conn.send(pack(frame))

    @on_io
    def _on_frame(self, conn: Conn, payload: bytes) -> None:
        """rt-io: route a frame to its caller, the controls, or the home;
        TypeError, which rt-io logs, for one of no link frame type."""
        self._conn = conn
        frame = unpack(payload)
        if isinstance(frame, Result):
            self._settle(frame)
        elif isinstance(frame, Control):
            self._controls.control(frame.frame)
        else:
            self.home.handle(frame)

    @on_io
    def _on_close(self, conn: Conn) -> None:
        """rt-io: the link ended: close this side and tell its controls."""
        self._conn = conn
        self._end()
        self._controls.link_ended()


def _answered_soon(op: str, timeout: float | None) -> bool:
    """Whether a home answers such a call soon, ready or not: it times it."""
    return op == "len" or is_brief(timeout)


def _outcome(answer: Decoded) -> Any:
    """The value of *answer*; raises its error, or StoppedError if cancelled."""
    if answer.error is not None:
        raise answer.error
    if answer.cancelled:
        raise StoppedError("stopped while waiting")
    return answer.value
