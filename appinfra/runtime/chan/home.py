# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The home side of a link: the objects this process hands across it, and
the calls on them that wait.

A call that cannot complete at once is parked in its object as a waiter, no
thread waiting for it. Every call gets exactly one Result, except a posted one
(an id below zero), which gets none."""

from __future__ import annotations

import functools
import itertools
import pickle
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ...log import Logger
from .chan import Chan
from .deadline import check_valid
from .errors import ClosedError
from .io import IO, Timer
from .link import (
    Call,
    Cancel,
    Codec,
    Homed,
    Release,
    Result,
    Return,
    Taken,
    describe,
    posted,
)
from .proxy import _ChanProxy
from .relay import Relays
from .waiter import Outcome, Waiter, Waiters


class _Export:
    """An object handed across the link, and how many times."""

    __slots__ = ("chan", "count")

    def __init__(self, chan: Chan[Any]) -> None:
        """*chan*, handed over once."""
        self.chan = chan
        self.count = 1


class _CallWaiter(Waiter):
    """A call parked in a Chan; its wake() answers the call."""

    __slots__ = ("call_id", "chan", "queue", "receiving", "timer", "_home")

    def __init__(
        self,
        home: Home,
        call: Call,
        chan: Chan[Any],
        queue: Waiters,
        value: Any = None,
    ) -> None:
        """A pending waiter for *call* in *queue* of *chan*, with a send's *value*."""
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
    calls of that side parked in them; handle() takes its frames in order."""

    def __init__(
        self, lg: Logger, io: IO, post: Callable[[Result], None], codec: Codec
    ) -> None:
        """Results go out through *post*, which must neither wait nor raise; it
        drops those of posted calls (link.posted())."""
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
        # or the link ends (State.inflight)
        self._handed: dict[int, Chan[Any]] = {}
        # The calls on objects that are proxies here, homed across another link
        self._relays = Relays(post)
        # Guards the tables and _closed. Taken after a Chan's lock,
        # never before: a waker holds the Chan's when it answers, so a path
        # holding this one drops it before taking a Chan's (_cancel, close)
        self._lock = threading.Lock()
        self._closed = False

    def register(self, obj: Chan[Any]) -> int:
        """Count one handing over of *obj*; its id, the same each time."""
        with self._lock:
            object_id = self._by_object.get(id(obj))
            if object_id is not None:
                self._objects[object_id].count += 1
                return object_id
            object_id = next(self._ids)
            self._objects[object_id] = _Export(obj)
            self._by_object[id(obj)] = object_id
            return object_id

    def handle(self, frame: Homed) -> None:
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
        """The link is ending: drop the objects, and end the parked calls unanswered."""
        with self._lock:
            self._closed = True
            self._objects.clear()
            self._by_object.clear()
            parked = list(self._parked.values())
            handed = list(self._handed.values())
            self._handed.clear()
        self._relays.close()
        for waiter in parked:
            waiter.chan._leave(waiter, waiter.queue, Outcome.GONE)
        for chan in handed:
            chan._kept()

    def _call(self, call: Call) -> None:
        """Run *call*; whatever it raises fails it alone."""
        try:
            self._run(call)
        except Exception as e:
            self._fail(call, e)

    def _run(self, call: Call) -> None:
        """Run *call* on its Chan, answered at once or parked: here, or across
        the link the Chan is a proxy of."""
        check_valid(call.timeout)  # as the Chan's own calls, before anything
        args = self._codec.decode(call.args)
        chan = self.exported(call.object_id)
        if chan is None:
            raise ClosedError("channel released or closed")
        if call.op == "close":
            chan.close()
            self._post(Result(call.call_id))
        elif call.op == "undeliverable":
            chan._undeliverable(args[0])
            self._post(Result(call.call_id))
        elif isinstance(chan, _ChanProxy):
            self._relays.start(call, chan._endpoint, chan._object_id, args)
        elif call.op == "len":
            self._post(Result(call.call_id, value=len(chan)))
        else:
            self._park(call, chan, args)

    def _fail(self, call: Call, error: Exception) -> None:
        """Answer *call* with *error*, and log it unless it is a ClosedError.
        A send's Chan is told too: its sender may not wait for the answer."""
        if call.op == "send":
            chan = self.exported(call.object_id)
            if chan is not None:
                chan._undeliverable(error)
        self._post(_error(call, error))
        if not isinstance(error, ClosedError):
            self._lg.error(
                "call from another process failed",
                extra={"op": call.op, "exception": error},
            )

    def _park(self, call: Call, chan: Chan[Any], args: tuple[Any, ...]) -> None:
        """Complete *call* on *chan* at once, or park it; ClosedError if closed."""
        sending = call.op == "send"
        state = chan._state
        with chan._lock:
            if sending:
                done, value, seq = state.put(args[0]), None, 0
            else:
                done, value, seq = state.take()
            if done:
                if not sending:
                    self._track(call.call_id, chan, counted=False)
                if not posted(call.call_id):  # its Result would be dropped: none made
                    self._post(Result(call.call_id, value=value, seq=seq))
                return
            if call.timeout == 0:
                self._post(_error(call, TimeoutError("channel not ready")))
                return
            queue = state.queue(sending)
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
        """release(), for a Release frame."""
        self.release(frame.object_id, frame.count)

    def release(self, object_id: int, count: int) -> None:
        """Release *count* handings over of *object_id*, dropped once all are."""
        with self._lock:
            export = self._objects.get(object_id)
            if export is None:
                return
            export.count -= count
            if export.count <= 0:
                del self._objects[object_id]
                del self._by_object[id(export.chan)]

    def _give_back(self, frame: Return) -> None:
        """Put the value of *frame* back in its object, in its send order."""
        try:
            # First, also where the value is not used: a Chan in it is released
            # only once decoded
            value = self._codec.decode(frame.value)
        except Exception as e:
            self._lg.warning(
                "returned value dropped: cannot be decoded",
                extra={"object_id": frame.object_id, "exception": e},
            )
            self._dropped(frame.call_id)
            return
        if self._relays.give_back(frame.call_id):
            return
        if self.exported(frame.object_id) is None:
            self._dropped(frame.call_id)
            return
        with self._lock:
            chan = self._handed.pop(frame.call_id, None)
        if chan is not None:  # None once the link ended: out of flight already
            with chan._lock:
                chan._state.give_back(value, frame.seq)

    def _track(self, call_id: int, chan: Chan[Any], *, counted: bool) -> None:
        """Mark the value of the receive *call_id* in flight on *chan*."""
        with self._lock:
            closed = self._closed
            if not closed:
                self._handed[call_id] = chan
        if closed:
            if counted:
                chan._state.kept()
        elif not counted:
            chan._state.out()

    def _dropped(self, call_id: int) -> None:
        """The value of the receive *call_id* is out of flight: kept, or lost."""
        if self._relays.taken(call_id):
            return
        with self._lock:
            chan = self._handed.pop(call_id, None)
        if chan is not None:
            chan._kept()

    def _cancel(self, call_id: int) -> None:
        """End the parked call *call_id* as cancelled, unless settled already."""
        self._relays.cancel(call_id)
        with self._lock:
            waiter = self._parked.get(call_id)
        if waiter is not None:
            waiter.chan._leave(waiter, waiter.queue, Outcome.GONE)

    def _answer(self, waiter: _CallWaiter) -> None:
        """Post the Result of a settled waiter, its deadline cancelled."""
        if waiter.timer is not None:
            waiter.timer.cancel()
        with self._lock:
            self._parked.pop(waiter.call_id, None)
            closed = self._closed
        if waiter.receiving and waiter.outcome is Outcome.DONE:
            # Handed a value, counted in flight (State._hand())
            self._track(waiter.call_id, waiter.chan, counted=True)
        if not closed:
            self._post(_result(waiter))

    def _post(self, result: Result) -> None:
        """Post *result* as it is; never waits and never raises."""
        self._post_frame(result)

    def ready(self, result: Result) -> Result:
        """*result* with its payload encoded; a failure becomes its call's error."""
        try:
            return self._encoded(result)
        except Exception as e:
            self._dropped(result.call_id)  # a value it held is lost
            error = RuntimeError(f"result could not be sent: {describe(e)}")
            return Result(result.call_id, error=self._codec.encode(error))

    def _encoded(self, result: Result) -> Result:
        """*result* with its value or error encoded, or an error naming what failed."""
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
                self._lg.error(
                    "value for another process cannot be encoded",
                    extra={"exception": e},
                )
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
