# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""One process's end of a link, open: the objects it homes for the other
side, and the calls it makes on objects homed there.

The link is a connection served by the process's rt-io (runtime/io.py); the
endpoint has no thread of its own. Each frame from the other side is handled
on rt-io as it comes: a Result goes to the caller waiting for it, the rest to
the home. This side's frames (calls, and the cancels, returns and releases of
its proxies) go through one outbox that never blocks, in the order posted,
and rt-io puts them on the link: a caller is never held by the link, on a
thread or on the loop, and a frame posted after another by one thread never
overtakes it. The home's Results go through the same outbox, encoded by rt-io
as they go out. Each caller encodes its own payload, so a value that cannot
cross fails there; a process Chan in it crosses as a reference to its home
(codec.py). Every frame from the other side is decoded on rt-io, in the
order frames come: a Chan a Result refers to is resolved before a Release
behind it is handled.

Payload code (a value's pickling and unpickling) runs on rt-io, which every
link and timer of the process shares: a payload slow to encode or decode
holds them all until it is done.

A stop of the caller's task ends only a wait, as on a local Chan: the call
posts a Cancel and waits on for the home's answer, the value of a call the
home decided first, or cancelled, raised as StoppedError. A caller that
leaves before its Result (a cancel, an interrupt) posts a Cancel too; a
Result that still comes, with a value received, goes back to the home as a
Return, to be received again in its send order: no value is lost. A caller
that keeps a value received posts a Taken: until one or the other comes,
the value is in flight at its home, whose closed Chan is not drained yet."""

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
    Push,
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
    """The side of a process task's run that the link's control frames (Stop,
    Report, Log, Ask, Answer) are for: the task in the parent, or in the
    child. Both calls
    run on rt-io: what waits in them holds every link of the process, as a
    record's handlers do with ProcessConfig.logs "rt-io", or a stop callback
    in the child."""

    def control(self, frame: Control) -> None:
        """A control frame from the other side."""

    def link_ended(self) -> None:
        """The link ended: the other side's frames are all handled, or this
        side closed it."""


@dataclass(frozen=True, slots=True)
class _Answer:
    """A Result, decoded on the reader: the *value* received, or the *error*
    its caller raises; *received* when a value was, numbered *seq*; *lost*
    when one was but could not be decoded; *cancelled* when the home ended
    the call on a Cancel."""

    value: Any = None
    error: BaseException | None = None
    received: bool = False
    lost: bool = False
    cancelled: bool = False
    seq: int = 0


class _Pending:
    """A call waiting for its Result: where it goes, how its caller waits,
    and what to do with a value if its caller left."""

    __slots__ = ("object_id", "op", "waiter", "answer", "stopped", "abandoned")

    def __init__(self, object_id: int, op: str, waiter: Waiter) -> None:
        """A call of *op* on *object_id*, its caller woken through *waiter*,
        which watches no stop token: a stop is handled by the endpoint."""
        self.object_id = object_id
        self.op = op
        self.waiter = waiter
        self.answer = _Answer()  # set before the waiter is woken
        self.stopped = False  # the Cancel of a stop posted: answer awaited
        self.abandoned = False  # the caller left: no one takes the answer


class Endpoint:
    """This process's end of one link: the Home of the objects it hands
    across, and the calls on objects homed on the other side. Made per link
    and process, from the end of the link this process uses."""

    def __init__(self, lg: Logger, io: IO, end: LinkEnd, controls: Controls) -> None:
        """Open *end* on *io*, which then serves this side of the link; its
        control frames, and its end, go to *controls*.

        Raises:
            ClosedError: If *io* is stopped; *end* is closed then.
            RuntimeError: If *end* was opened or released here already.
        """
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
        self._codec = LinkCodec(self)  # process Chans in payloads as references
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
        """The proxy of *object_id*, homed on the other side and handed over
        once more, as a message carrying it would make it: the same proxy
        while it lives, its handings over released once it is gone."""
        return self._codec._proxy(object_id)

    def call(
        self, object_id: int, op: str, args: tuple[Any, ...], timeout: float | None
    ) -> Any:
        """Run *op* with *args* on the object *object_id* homed on the other
        side, and return its value, waiting for its Result; the *timeout* is
        kept at the home. A stop of the caller's task cancels the call at
        the home and waits on for its answer. A call left with an exception
        (an interrupt) is abandoned, its value given back.

        Raises:
            ClosedError: If the link is closed, or the call raised it there.
            StoppedError: If the task's token is stopped and the home ended
                the call, waiting, on its Cancel.
            Exception: As *op* raised it at the home, and as the codec does
                for arguments that cannot be encoded or a value that cannot
                be decoded here.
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
        """Run *op* with *args* on the object *object_id* homed on the other
        side, without waiting: its Result is dropped as it comes. Posted in
        order with this side's calls, so a call made after it runs after it.
        Nothing once the link is closed.

        Raises:
            Exception: As the codec does for arguments that cannot be encoded.
        """
        data = self._codec.encode(args)
        with self._lock:
            if self._closed:
                return
            call_id = next(self._ids)  # no pending call: _settle() drops it
        self._post(Call(call_id, object_id, op, data, None))

    def send_control(self, frame: Control) -> None:
        """Post *frame* to the other side, behind every frame posted before
        it: a Report the child posts last comes after all its proxies posted.
        Never waits, takes no lock; nothing once the link is closed. A stop
        callback calls this from the stopping thread."""
        self._post(frame)

    def release(self, object_id: int, count: int) -> None:
        """Post a Release of *count* handings over of *object_id*, homed on
        the other side: its proxy here is gone. Called by the proxy's
        finalizer, at any point of any thread: takes no lock, and once the
        link is closed the frame goes nowhere."""
        self._post(Release(object_id, count))

    def finish(self) -> None:
        """End this side once the other side has ended: wait until its end
        of the link is read, every frame it sent before handled (rt-io then
        closes this side), and close. For a side whose peer is gone or
        ending, as a process task's child once reaped: nothing else is
        waited for."""
        self._link_ended.wait()
        self.close()

    def close(self) -> None:
        """End this side of the link: the waiting calls raise ClosedError,
        the home drops its objects, and the frames posted so far (a proxy's
        close(), a Release) are put on the link before it closes; idempotent.
        Off rt-io, returns once the link is closed: those frames are written,
        or the other side is gone. On rt-io (the link's end, read), returns
        at once."""
        self._end()
        if not self._io.on_thread():
            self._conn.closed.wait()

    def _end(self) -> None:
        """Fail the waiting calls, close the home, and queue the link's
        close behind the frames posted so far; once."""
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
        """Post the Call; its id, and the pending call its Result goes to,
        its caller woken through *waiter*.

        Raises:
            ClosedError: If the link is closed.
        """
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
        """The token of *call_id*'s caller stopped: cancel the call at the
        home, whose answer the caller waits for. On the stopping thread, or
        the caller's for a token stopped already: posted after the Call, the
        Cancel ends only a call that parked."""
        with self._lock:
            if self._pending.get(call_id) is not pending or pending.stopped:
                return
            pending.stopped = True
        self._post(Cancel(call_id))

    def _abandon(self, call_id: int, pending: _Pending) -> None:
        """The caller of *call_id* left: cancel the call if its Result has
        not come, else give back the value the Result holds."""
        with self._lock:
            waiting = self._pending.get(call_id) is pending
            if waiting:
                pending.abandoned = True
        if not waiting:  # answered before the caller left
            self._give_back(call_id, pending, pending.answer)
        elif not pending.stopped:  # else a stop's Cancel is on its way
            self._post(Cancel(call_id))

    def _kept(self, call_id: int, pending: _Pending) -> Any:
        """The outcome of *call_id* for its caller, who keeps it: a value a
        receive carried, or one lost decoding it, is out of flight at the
        home (Taken).

        Raises:
            As _outcome().
        """
        answer = pending.answer
        if pending.op == "recv" and (answer.received or answer.lost):
            self._post(Taken(call_id))
        return _outcome(answer)

    def _decoded(self, result: Result) -> _Answer:
        """Reader: *result* decoded, in the order frames come, so a Chan it
        refers to is resolved before a Release behind it is read. A payload
        that cannot be decoded is its caller's error."""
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
        """Reader: hand *result*, decoded, to its caller; give back its value
        if the caller left. Under the lock, so an abandon sees it delivered
        or not."""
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
        """Return the value *answer* received for the caller of *call_id*,
        who left, to be received again at the home in its send order: encoded
        anew, its Chans as this side holds them. One that could not be
        decoded here, or decoded but cannot be encoded again, is lost, and
        logged: Taken, so the home no longer waits for it."""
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
        """Queue *frame* for rt-io; never waits, never raises, and takes no
        lock. Once the outbox is ended the frame goes nowhere (a plain read
        of the flag: one posted as it ends lands behind _END, and is dropped
        with the queue).

        One drain is queued for any number of frames posted before it runs:
        a drain clears _draining before it takes a frame, so a frame put
        after it took the last one finds _draining clear, or set by a post
        that queued another drain, which runs after it."""
        if self._ended:
            return
        self._outbox.put(frame)
        if not self._draining:
            self._draining = True
            self._io.call_soon(self._drain)

    def _drain(self) -> None:
        """rt-io: the frames in the outbox as it starts onto the link, or up
        to _END, which closes the link. A frame posted meanwhile goes in a
        later drain, which its posting queued (_post()): a stream of posts
        never holds rt-io from its other links and timers. A frame that fails
        to go is lost, its error raised to rt-io, which logs it; the frames
        behind it get a drain of their own."""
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
        """rt-io: put *frame* on the link, a Result made ready by the home;
        with the link gone (the other side, or this one closing), the frame
        goes with it. No frame is longer than the link carries: its payload
        is at most the codec's MAX_PAYLOAD, which fails its encoding past
        that."""
        if isinstance(frame, Result):
            frame = self.home.ready(frame)
        with contextlib.suppress(ClosedError):
            self._conn.send(pickle.dumps(frame, pickle.HIGHEST_PROTOCOL))

    def _on_frame(self, conn: Conn, payload: bytes) -> None:
        """rt-io: a frame from the other side to its caller or the home. It
        can come before the endpoint is made: the connection is kept from
        it, for the frames this side answers with."""
        self._conn = conn
        frame = pickle.loads(payload)
        if isinstance(frame, Result):
            self._settle(frame)
        elif isinstance(frame, Stop | Report | Log | Ask | Answer):
            self._controls.control(frame)
        elif not isinstance(frame, Push):
            self.home.handle(frame)

    def _on_close(self, conn: Conn) -> None:
        """rt-io: the link ended, the other side's frames all handled, or
        this side's close is done: this side closes, if it has not, without
        waiting for rt-io, which runs it, and its controls are told. It can
        come before the endpoint is made (an end the other side closed at
        once): the connection is kept from it, as in _on_frame()."""
        self._conn = conn
        self._end()
        self._link_ended.set()
        self._controls.link_ended()


def _outcome(answer: _Answer) -> Any:
    """The value of *answer*.

    Raises:
        StoppedError: If the home ended the call on a stop's Cancel.
        Exception: The error the call raised at the home, or the codec's for
            a payload that cannot be decoded here.
    """
    if answer.error is not None:
        raise answer.error
    if answer.cancelled:
        raise StoppedError("task stopped")
    return answer.value
