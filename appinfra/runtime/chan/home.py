# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The home side of a link: the objects this process hands across it, and
the calls on them that wait.

A call that cannot complete at once is parked in the object as one more
waiter, a _CallWaiter, beside the threads and coroutines of this process: no
thread waits for it. Settled under the object's lock, exactly once, it posts
its Result as it is, to the endpoint's outbox, which never blocks, in order
with every other frame this side sends; ready() encodes it as it goes out,
outside every lock (the endpoint calls it on rt-io). Its deadline, made as
the call parks, is an rt-io timer, cancelled as the call settles. A Cancel ends
a pending call as cancelled and changes nothing for one already settled,
whose Result is on its way: a call gets one Result, so no value is lost or
delivered twice."""

from __future__ import annotations

import functools
import itertools
import pickle
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ...log import Logger
from ..io import IO, Timer
from .chan import Chan, _check_valid
from .errors import ClosedError
from .link import Call, Cancel, Codec, Release, Result, Return, Taken, describe
from .waiter import Outcome, Waiter


class _Export:
    """An object handed across the link, and how many times: a release
    counts down the handings over its proxy received."""

    __slots__ = ("chan", "count")

    def __init__(self, chan: Chan[Any]) -> None:
        """*chan*, handed over once."""
        self.chan = chan
        self.count = 1


class _CallWaiter(Waiter):
    """A call parked in a Chan, waiting there as a thread's waiter would. Its
    wake() answers the call: under the Chan's lock, so it only queues."""

    __slots__ = ("call_id", "chan", "queue", "receiving", "timer", "_home")

    def __init__(
        self,
        home: Home,
        call: Call,
        chan: Chan[Any],
        queue: deque[Waiter],
        value: Any = None,
    ) -> None:
        """A pending waiter for *call* in *queue* of *chan*, carrying *value*
        if it is a send's."""
        super().__init__(value)
        self.call_id = call.call_id
        self.chan = chan
        self.queue = queue
        self.receiving = call.op == "recv"
        # Its deadline, if it has one; set and cancelled under the Chan's lock.
        # The timer holds the waiter, with a send's value, until cancelled
        # (which lets go of it at once) or run
        self.timer: Timer | None = None
        self._home = home

    def wake(self) -> None:
        """Answer the call with how its wait ended."""
        self._home._answer(self)


class Home:
    """The objects this process homes for the other side of one link, and the
    calls of that side parked in them. Made per link and process; handle()
    takes the frames meant for the home, in the order they arrive."""

    def __init__(
        self, lg: Logger, io: IO, post: Callable[[Result], None], codec: Codec
    ) -> None:
        """The home side of a link: its Results go out through *post*, which
        never waits nor raises, and is called under a Chan's lock; each is
        made ready() before it is sent. The deadlines of its parked calls
        are timers on *io*. The payloads of its frames are encoded and
        decoded with *codec*."""
        self._lg = lg
        self._io = io
        self._post_frame = post
        self._codec = codec
        self._ids = itertools.count(1)
        self._objects: dict[int, _Export] = {}
        self._by_object: dict[int, int] = {}  # id() of an object: its id here
        self._parked: dict[int, _CallWaiter] = {}
        # The Chan of each receive whose value was posted to the other side:
        # in flight there until a Taken or a Return for the call comes back,
        # or the link ends (Chan._inflight)
        self._handed: dict[int, Chan[Any]] = {}
        # Guards the tables and _closed. Taken after a Chan's lock,
        # never before: a waker holds the Chan's when it answers, so a path
        # holding this one drops it before taking a Chan's (_cancel, close)
        self._lock = threading.Lock()
        self._closed = False

    def register(self, obj: Chan[Any]) -> int:
        """Hand *obj* across the link: its id, the same each time, by which
        the other side's proxy calls it. The home holds it until the proxy
        has released every handing over, or the link ends."""
        with self._lock:
            object_id = self._by_object.get(id(obj))
            if object_id is not None:
                self._objects[object_id].count += 1
                return object_id
            object_id = next(self._ids)
            self._objects[object_id] = _Export(obj)
            self._by_object[id(obj)] = object_id
            return object_id

    def handle(self, frame: Call | Cancel | Return | Taken | Release) -> None:
        """Act on a frame from the other side, without waiting."""
        if isinstance(frame, Call):
            self._call(frame)
        elif isinstance(frame, Cancel):
            self._cancel(frame.call_id)
        elif isinstance(frame, Return):
            self._give_back(frame)
        elif isinstance(frame, Taken):
            self._dropped(frame.call_id)
        else:
            self._release(frame)

    def close(self) -> None:
        """The link is ending: drop the objects, and end the parked calls
        without an answer, as no one is left to read it, their deadlines
        cancelled. The Results decided before were posted already: they go
        out ahead of the link's end. The values they carry are out of flight:
        with the other side gone, none comes back."""
        with self._lock:
            self._closed = True
            self._objects.clear()
            self._by_object.clear()
            parked = list(self._parked.values())
            handed = list(self._handed.values())
            self._handed.clear()
        for waiter in parked:
            waiter.chan._leave(waiter, waiter.queue, Outcome.GONE)
        for chan in handed:
            chan._kept()

    def _call(self, call: Call) -> None:
        """Run *call* on its object: answered at once if it completes, else
        parked until its object is ready, its deadline, or a Cancel."""
        try:
            _check_valid(call.timeout)  # as the Chan's own calls, before anything
            args = self._codec.decode(call.args)
        except Exception as e:  # its arguments, undecodable here, fail the call alone
            self._post(_error(call, e))
            return
        chan = self.exported(call.object_id)
        if chan is None:
            self._post(_error(call, ClosedError("channel released or closed")))
            return
        if call.op == "close":
            chan.close()
            self._post(Result(call.call_id))
            return
        if call.op == "len":
            self._post(Result(call.call_id, value=len(chan)))
            return
        try:
            self._park(call, chan, args)
        except ClosedError as e:
            self._post(_error(call, e))

    def _park(self, call: Call, chan: Chan[Any], args: tuple[Any, ...]) -> None:
        """Complete *call*, with its decoded *args*, on *chan* at once,
        answering it, or leave a waiter for it there, with its deadline.
        Both under one hold of *chan*'s lock, as Chan's own send() and
        recv(): a hand-over cannot slip between the call finding it not
        ready and its waiter queueing, and the waiter has its timer before
        anything can settle it.

        Raises:
            ClosedError: If *chan* is closed (and, receiving, drained), or the
                home is, before the call would park.
        """
        sending = call.op == "send"
        with chan._lock:
            if sending:
                done, value, seq = chan._put(args[0]), None, 0
            else:
                done, value, seq = chan._take()
            if done:
                if not sending:
                    self._track(call.call_id, chan, counted=False)
                self._post(Result(call.call_id, value=value, seq=seq))
                return
            if call.timeout == 0:
                self._post(_error(call, TimeoutError("channel not ready")))
                return
            queue = chan._queue(sending)
            waiter = _CallWaiter(self, call, chan, queue, args[0] if sending else None)
            with self._lock:
                # A close since _call() found the Chan: parked, the call would
                # take a value whose Result no one reads
                if self._closed:
                    raise ClosedError("home closed")
                self._parked[call.call_id] = waiter
            if call.timeout is not None:
                # Still parked then, it leaves with TIMEOUT; settled before,
                # its timer is cancelled, or _leave() finds it settled
                expire = functools.partial(chan._leave, waiter, queue, Outcome.TIMEOUT)
                waiter.timer = self._io.call_at(time.monotonic() + call.timeout, expire)
            queue.append(waiter)

    def exported(self, object_id: int) -> Chan[Any] | None:
        """The object *object_id*, or None once released or the link ended."""
        with self._lock:
            export = self._objects.get(object_id)
        return None if export is None else export.chan

    def _release(self, frame: Release) -> None:
        """Count *frame*'s handings over as released; drop the object once
        all are. A release counts only the handings over that reached its
        proxy: one still on its way keeps the object."""
        self.release(frame.object_id, frame.count)

    def release(self, object_id: int, count: int) -> None:
        """Count *count* handings over of *object_id* as released, also for
        ones that never reached a proxy (an encoding that failed); drop the
        object once all are."""
        with self._lock:
            export = self._objects.get(object_id)
            if export is None:
                return
            export.count -= count
            if export.count <= 0:
                del self._objects[object_id]
                del self._by_object[id(export.chan)]

    def _give_back(self, frame: Return) -> None:
        """Put the value of *frame* back in its object, received again in its
        send order, as a local receive that left after the hand-over does.
        Dropped with the object: released, no proxy is left to receive it.
        Decoded even then: the Chans the other side handed over in it are
        released by the proxies decoding makes, once the value is dropped.

        Dropped too if it cannot be decoded: it can fail to be rebuilt (a
        __reduce__ whose constructor raises), and the failure stays with it:
        raised here, it would end the reader, and the link with it."""
        try:
            value = self._codec.decode(frame.value)
        except Exception as e:
            self._lg.warning(
                "returned value dropped: cannot be decoded",
                extra={"object_id": frame.object_id, "exception": e},
            )
            self._dropped(frame.call_id)
            return
        if self.exported(frame.object_id) is None:
            self._dropped(frame.call_id)
            return
        with self._lock:
            chan = self._handed.pop(frame.call_id, None)
        if chan is not None:  # None once the link ended: out of flight already
            with chan._lock:
                chan._return(value, frame.seq, counted=True)

    def _track(self, call_id: int, chan: Chan[Any], *, counted: bool) -> None:
        """The value of the receive *call_id* goes to the other side: in
        flight on *chan* until a Taken or a Return for it; *counted* already
        if a parked call was handed it. Under *chan*'s lock. With the link
        ended, its Result goes nowhere: out of flight at once."""
        with self._lock:
            closed = self._closed
            if not closed:
                self._handed[call_id] = chan
        if closed:
            if counted:
                chan._kept_locked()
        elif not counted:
            chan._inflight += 1

    def _dropped(self, call_id: int) -> None:
        """The value of the receive *call_id* is out of flight: kept by its
        caller across the link (Taken), or lost (it could not cross, or its
        object is gone). Nothing for a call that carried none."""
        with self._lock:
            chan = self._handed.pop(call_id, None)
        if chan is not None:
            chan._kept()

    def _cancel(self, call_id: int) -> None:
        """End the parked call *call_id* as cancelled; nothing for one settled
        or answered already. _leave(), not _gone(): a value handed to a
        parked receive is in its Result; the proxy gives it back, with a
        Return, if its caller left."""
        with self._lock:
            waiter = self._parked.get(call_id)
        if waiter is not None:
            waiter.chan._leave(waiter, waiter.queue, Outcome.GONE)

    def _answer(self, waiter: _CallWaiter) -> None:
        """Queue the Result of a settled waiter, its deadline cancelled; under
        its Chan's lock. A cancelled timer lets go of the waiter at once, and
        rt-io drops it from its heap (IO._push())."""
        if waiter.timer is not None:
            waiter.timer.cancel()
        with self._lock:
            self._parked.pop(waiter.call_id, None)
            closed = self._closed
        if waiter.receiving and waiter.outcome is Outcome.DONE:
            # Handed a value, counted in flight (Chan._hand())
            self._track(waiter.call_id, waiter.chan, counted=True)
        if not closed:
            self._post(_result(waiter))

    def _post(self, result: Result) -> None:
        """Post *result* as it is; never waits and never raises: a waker
        calls this under its Chan's lock, where an error would fail an
        unrelated call."""
        self._post_frame(result)

    def ready(self, result: Result) -> Result:
        """*result*, posted by this home, with its payload encoded: as it goes
        out, outside every lock (encoding runs the payload's own code).
        Whatever fails in making it ready fails its call alone: the Results
        after it go on.

        The caller holds *result*, with its value, until the encoded one is
        sent: a proxy in it lives on at least until then, so its Release is
        posted after it, and the other side decodes the reference before it
        releases the Chan."""
        try:
            return self._encoded(result)
        except Exception as e:
            self._dropped(result.call_id)  # a value it held is lost
            error = RuntimeError(f"result could not be sent: {describe(e)}")
            return Result(result.call_id, error=self._codec.encode(error))

    def _encoded(self, result: Result) -> Result:
        """*result* with its value or its error encoded. A value that cannot
        be pickled fails its call in its place, so the results after it still
        go; the value is lost: the call took it, and it could never cross the
        link. An error that cannot be pickled crosses as a RuntimeError
        naming it."""
        if result.error is not None:
            try:
                return replace(result, error=self._codec.encode(result.error))
            except Exception as e:  # pickle.dumps() raises what a reduce does
                name = type(result.error).__qualname__
                error: BaseException = RuntimeError(
                    f"error not picklable: {name}: {describe(e)}"
                )
        elif result.cancelled:
            return result
        else:
            try:
                return replace(result, value=self._codec.encode(result.value))
            except Exception as e:
                self._dropped(result.call_id)  # the value is lost, out of flight
                error = pickle.PicklingError(f"result not picklable: {describe(e)}")
        return Result(result.call_id, error=self._codec.encode(error))


def _result(waiter: _CallWaiter) -> Result:
    """The Result of a settled waiter."""
    outcome = waiter.outcome
    if outcome is Outcome.DONE:
        if waiter.receiving:
            return Result(waiter.call_id, value=waiter.value, seq=waiter.seq)
        return Result(waiter.call_id)
    if outcome is Outcome.GONE:
        return Result(waiter.call_id, cancelled=True)
    if outcome is Outcome.CLOSED:
        return Result(waiter.call_id, error=ClosedError("channel closed"))
    return Result(waiter.call_id, error=TimeoutError("channel not ready"))


def _error(call: Call, error: BaseException) -> Result:
    """The Result of *call* failing with *error* before it waited."""
    return Result(call.call_id, error=error)
