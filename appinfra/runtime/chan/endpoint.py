# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""One process's end of a link, open: the objects it homes for the other
side, and the calls it makes on objects homed there.

The endpoint has no thread: rt-io (runtime/io.py) handles the other side's
frames in order, and sends this side's in the order posted."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import pickle
import queue
import threading
from dataclasses import dataclass
from typing import Any, Protocol, cast

from ...log import Logger
from ..errors import StoppedError
from ..io import IO, Conn
from .chan import _on_stop
from .codec import LinkCodec
from .errors import ClosedError
from .home import Home
from .link import (
    Answer,
    Ask,
    Call,
    Cancel,
    Control,
    Frame,
    LinkEnd,
    Log,
    Release,
    Report,
    Result,
    Return,
    Stop,
    Taken,
    describe,
)
from .waiter import LoopWaiter, Outcome, ThreadWaiter, Waiter

# Queued behind the last frame by close(): the link closes once it is sent
_END = object()


class Controls(Protocol):
    """The receiver of a link's control frames; both calls run on rt-io."""

    def control(self, frame: Control) -> None:
        """A control frame from the other side."""

    def link_ended(self) -> None:
        """The link ended: the other side's frames handled, or this side closed."""


@dataclass(frozen=True, slots=True)
class _Answer:
    """A decoded Result: the *value* received, or the *error* its caller raises;
    *lost* when a value could not be decoded."""

    value: Any = None
    error: BaseException | None = None
    received: bool = False
    lost: bool = False
    cancelled: bool = False
    seq: int = 0


class _Pending:
    """A call waiting for its Result, and the waiter of its caller."""

    __slots__ = ("object_id", "op", "waiter", "answer", "stopped", "abandoned")

    def __init__(self, object_id: int, op: str, waiter: Waiter) -> None:
        """A call of *op* on *object_id*, its caller woken through *waiter*."""
        self.object_id = object_id
        self.op = op
        self.waiter = waiter
        self.answer = _Answer()  # set before the waiter is woken
        self.stopped = False  # the Cancel of a stop posted: answer awaited
        self.abandoned = False  # the caller left: no one takes the answer


class Endpoint:
    """This process's end of one link: the Home of the objects it hands
    across, and the calls on objects homed on the other side."""

    def __init__(self, lg: Logger, io: IO, end: LinkEnd, controls: Controls) -> None:
        """Open *end* on *io*; ClosedError, and *end* closed, if *io* is stopped."""
        self._lg = lg
        self._io = io
        self._controls = controls
        # Every frame this side sends, the home's Results too, in the order
        # posted, then _END. Never blocks, and put() is safe from a finalizer
        # at any point (a proxy's Release)
        self._outbox: queue.SimpleQueue[Frame | object] = queue.SimpleQueue()
        # A drain of the outbox is queued on rt-io; read and set without a
        # lock (_post() takes none): see _post()
        self._draining = False
        self._codec = LinkCodec(self)  # Chans in payloads as references
        self.home = Home(self._lg, io, self._post, self._codec)
        # Guards _pending and _closed; held only for table changes
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: dict[int, _Pending] = {}
        self._closed = False
        # Set once the outbox is ended, after the home's last Results: a
        # frame posted later goes nowhere
        self._ended = False
        # The link ended: the other side's end read, its frames handled, or
        # this side's own close done
        self._link_ended = threading.Event()
        try:
            self._conn = end.open(io, self._on_frame, self._on_close)
        except BaseException:
            self.home.close()
            raise

    def proxy(self, object_id: int) -> Any:
        """The proxy of *object_id*, homed on the other side: one per object."""
        return self._codec._proxy(object_id)

    def call(
        self, object_id: int, op: str, args: tuple[Any, ...], timeout: float | None
    ) -> Any:
        """Run *op* with *args* on *object_id* at its home, and return its value.

        Raises:
            ClosedError: If the link is closed, or the call raised it there.
            StoppedError: If the caller's task stopped while the call waited.
            Exception: As *op* raised it at the home, or the codec's.
        """
        waiter = ThreadWaiter()
        call_id, pending = self._start(object_id, op, args, timeout, waiter)
        try:
            remove = _on_stop(lambda: self._stop(call_id, pending))
            try:
                waiter.wait(None)
            finally:
                remove()
        except BaseException:
            self._abandon(call_id, pending)
            raise
        return self._kept(call_id, pending)

    async def acall(
        self, object_id: int, op: str, args: tuple[Any, ...], timeout: float | None
    ) -> Any:
        """call(), awaited on the loop; a cancelled call is abandoned."""
        waiter = LoopWaiter(asyncio.get_running_loop())
        call_id, pending = self._start(object_id, op, args, timeout, waiter)
        try:
            remove = _on_stop(lambda: self._stop(call_id, pending))
            try:
                await waiter.future
            finally:
                remove()
        except BaseException:
            self._abandon(call_id, pending)
            raise
        return self._kept(call_id, pending)  # no await before: no cancel between

    def post(self, object_id: int, op: str, args: tuple[Any, ...]) -> None:
        """call() without waiting for the Result; nothing once the link is closed."""
        data = self._codec.encode(args)
        with self._lock:
            if self._closed:
                return
            call_id = next(self._ids)  # no pending call: _settle() drops it
        self._post(Call(call_id, object_id, op, data, None))

    def send_control(self, frame: Control) -> None:
        """Post *frame* to the other side, in order; never waits, takes no lock."""
        self._post(frame)

    def release(self, object_id: int, count: int) -> None:
        """Post a Release of *count* handings over of *object_id*; takes no lock."""
        self._post(Release(object_id, count))

    def finish(self) -> None:
        """Wait until the other side's end is read, its frames handled; then close."""
        self._link_ended.wait()
        self.close()

    def close(self) -> None:
        """End this side: waiting calls raise ClosedError; idempotent."""
        self._end()
        if not self._io.on_thread():
            self._conn.closed.wait()

    def _end(self) -> None:
        """Fail the waiting calls, close the home, and queue the link's close."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
            for call in pending:
                call.answer = _Answer(error=ClosedError("link closed"))
                call.waiter.settle(Outcome.DONE)
        self.home.close()  # its decided Results posted
        self._ended = True
        self._outbox.put(_END)
        self._io.call_soon(self._drain)

    def _start(
        self,
        object_id: int,
        op: str,
        args: tuple[Any, ...],
        timeout: float | None,
        waiter: Waiter,
    ) -> tuple[int, _Pending]:
        """Post the Call; its id and its pending call. ClosedError if closed."""
        data = self._codec.encode(args)  # here: what cannot cross fails here
        pending = _Pending(object_id, op, waiter)
        with self._lock:
            if self._closed:
                raise ClosedError("link closed")
            call_id = next(self._ids)
            self._pending[call_id] = pending
        self._post(Call(call_id, object_id, op, data, timeout))
        return call_id, pending

    def _stop(self, call_id: int, pending: _Pending) -> None:
        """The caller's token stopped: post a Cancel of *call_id*, once."""
        with self._lock:
            if self._pending.get(call_id) is not pending or pending.stopped:
                return
            pending.stopped = True
        self._post(Cancel(call_id))

    def _abandon(self, call_id: int, pending: _Pending) -> None:
        """The caller of *call_id* left: cancel the call, or give its value back."""
        with self._lock:
            waiting = self._pending.get(call_id) is pending
            if waiting:
                pending.abandoned = True
        if not waiting:  # answered before the caller left
            self._give_back(call_id, pending, pending.answer)
        elif not pending.stopped:  # else a stop's Cancel is on its way
            self._post(Cancel(call_id))

    def _kept(self, call_id: int, pending: _Pending) -> Any:
        """The outcome of *call_id* for its caller, as _outcome()."""
        answer = pending.answer
        if pending.op == "recv" and (answer.received or answer.lost):
            self._post(Taken(call_id))
        return _outcome(answer)

    def _decoded(self, result: Result) -> _Answer:
        """*result* decoded; a payload that cannot be is its caller's error."""
        if result.cancelled:
            return _Answer(cancelled=True)
        if result.error is not None:
            try:
                error = self._codec.decode(result.error)
            except Exception as e:
                error = RuntimeError(
                    f"error at the home cannot be decoded here: {describe(e)}"
                )
                error.__cause__ = e
            return _Answer(error=error)
        try:
            value = self._codec.decode(result.value)
        except Exception as e:
            return _Answer(error=e, lost=True)
        return _Answer(value, received=True, seq=result.seq)

    def _settle(self, result: Result) -> None:
        """Hand *result* to its caller, or give its value back if the caller left."""
        answer = self._decoded(result)
        with self._lock:
            pending = self._pending.pop(result.call_id, None)
            if pending is None:
                return
            if not pending.abandoned:
                pending.answer = answer
                pending.waiter.settle(Outcome.DONE)  # wakes, waits for nothing
                return
        self._give_back(result.call_id, pending, answer)

    def _give_back(self, call_id: int, pending: _Pending, answer: _Answer) -> None:
        """Return a received value to the home; one that cannot cross is logged."""
        if pending.op != "recv":
            return
        if answer.lost:
            self._lg.warning(
                "received value dropped: cannot be decoded",
                extra={"object_id": pending.object_id, "exception": answer.error},
            )
            self._post(Taken(call_id))
            return
        if not answer.received:
            return
        try:
            data = self._codec.encode(answer.value)
        except Exception as e:
            self._lg.warning(
                "given-back value dropped: cannot be encoded again",
                extra={"object_id": pending.object_id, "exception": e},
            )
            self._post(Taken(call_id))
            return
        self._post(Return(pending.object_id, data, answer.seq, call_id))

    def _post(self, frame: Frame) -> None:
        """Queue *frame* for rt-io; never waits, never raises, takes no lock."""
        if self._ended:
            return
        self._outbox.put(frame)
        if not self._draining:
            self._draining = True
            self._io.call_soon(self._drain)

    def _drain(self) -> None:
        """rt-io: send the frames queued so far, up to _END, which closes the link."""
        self._draining = False
        try:
            for _ in range(self._outbox.qsize()):
                frame = self._outbox.get_nowait()
                if frame is _END:
                    self._conn.close()  # once the frames before it are written
                    return
                self._send(cast(Frame, frame))
                del frame  # not kept, with its payload, until the next one
        except Exception:
            if not self._outbox.empty() and not self._draining:
                self._draining = True
                self._io.call_soon(self._drain)
            raise

    def _send(self, frame: Frame) -> None:
        """rt-io: put *frame* on the link; dropped if the link is gone."""
        if isinstance(frame, Result):
            frame = self.home.ready(frame)
        with contextlib.suppress(ClosedError):
            self._conn.send(pickle.dumps(frame, pickle.HIGHEST_PROTOCOL))

    def _on_frame(self, conn: Conn, payload: bytes) -> None:
        """rt-io: route a frame to its caller, the controls, or the home."""
        self._conn = conn
        frame = pickle.loads(payload)
        if isinstance(frame, Result):
            self._settle(frame)
        elif isinstance(frame, Stop | Report | Log | Ask | Answer):
            self._controls.control(frame)
        else:
            self.home.handle(frame)

    def _on_close(self, conn: Conn) -> None:
        """rt-io: the link ended: close this side and tell its controls."""
        self._conn = conn
        self._end()
        self._link_ended.set()
        self._controls.link_ended()


def _outcome(answer: _Answer) -> Any:
    """The value of *answer*; raises its error, or StoppedError if cancelled."""
    if answer.error is not None:
        raise answer.error
    if answer.cancelled:
        raise StoppedError("task stopped")
    return answer.value
