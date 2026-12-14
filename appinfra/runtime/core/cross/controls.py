# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process task's run, between the runtime and its child: the run's link,
the runtime's logger, and the control frames the two send each other over
the link (send_control(), in the link's Control frame).

Control frames:
    Stop           parent -> child the process task was stopped
    Report         child -> parent how the task ended, the child's last frame
    Log            child -> parent a record the child logged
    Ask            child -> parent a request to the parent's runtime
    Answer         parent -> child the answer to the Ask of the same seq
    TaskStop       either way     stop the task the other side runs
    TaskEnd        either way     how the task this side runs ended, or its loss
    TaskAccepted   parent -> child the parent placed a task the child asked for
    TaskUnspawned  child -> parent the child never spawned a task it joined

The Task frames are about one task each, routed by its id to the receiver
the task has on that side (Receivers): the child's own tasks the parent holds
(joined.py), and the tasks the child asks the parent to spawn (remote.py).

Crossing is the parent's side of one run; the module functions are the
child's side."""

from __future__ import annotations

import contextlib
import itertools
import logging
import pickle
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ....log import Logger
from ....log.mp.carry import Carried
from ...chan.endpoint import Controls, Endpoint
from ...chan.errors import ClosedError
from ...chan.handing import handing
from ...chan.io import IO
from ...chan.link import LinkEnd, link
from ...chan.stop import StopSignal
from ...relay import Relay

# Seconds a run's end waits for the child's records to be handled; past it,
# their handling goes on, on the relay's thread
_DRAIN_WAIT = 5.0


@dataclass(frozen=True, slots=True)
class Stop:
    """Parent -> child: the task was stopped; the child cancels its own."""


@dataclass(frozen=True, slots=True)
class Report:
    """Child -> parent: how the task ended, pickled; the child's last frame."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class Log:
    """Child -> parent: a record the child logged, pickled."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class Ask:
    """Child -> parent: a request *op* to the parent's runtime, numbered *seq*."""

    seq: int
    op: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class Answer:
    """Parent -> child: the answer to the Ask *seq*: a pickled value, or *error*."""

    seq: int
    payload: bytes = b""
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TaskFrame:
    """A control frame about one task, *key*: routed to its receiver there."""

    key: int


@dataclass(frozen=True, slots=True)
class TaskStop(TaskFrame):
    """Either way: stop task *key*, which the other side runs, at *level*, a
    cancel or a kill."""

    level: int


@dataclass(frozen=True, slots=True)
class TaskEnd(TaskFrame):
    """Either way: how task *key*, which this side runs, ended, or that it
    was lost: a Told, encoded for the link as *data*; its error's traceback
    *trace*, if sent apart."""

    data: bytes
    trace: str | None


@dataclass(frozen=True, slots=True)
class TaskAccepted(TaskFrame):
    """Parent -> child: task *key*, which the child asked for, is placed."""


@dataclass(frozen=True, slots=True)
class TaskUnspawned(TaskFrame):
    """Child -> parent: task *key* was never spawned: its spawn() raised."""


def unknown(frame: object) -> TypeError:
    """What a side raises, on rt-io, for a control frame it does not know."""
    return TypeError(f"unknown control frame: {type(frame).__name__}")


class Receiver(Protocol):
    """What a link's frames about one task go to; both calls run on rt-io."""

    def control(self, frame: TaskFrame) -> None:
        """A frame about its task."""

    def link_ended(self) -> None:
        """The link ended: no frame comes any more."""


class Receivers:
    """One side's receivers of a link's task frames, by key; frames of the
    types it *takes* only, those for no receiver dropped."""

    def __init__(self, takes: tuple[type[TaskFrame], ...]) -> None:
        self._takes = takes
        self._lock = threading.Lock()  # guards _by_key and _ended
        self._by_key: dict[int, Receiver] = {}
        self._ended = False

    def add(self, key: int, receiver: Receiver) -> bool:
        """Route frames about task *key* to *receiver*; False, and nothing
        routed, once the link has ended."""
        with self._lock:
            if self._ended:
                return False
            self._by_key[key] = receiver
            return True

    def remove(self, key: int) -> None:
        """Route no more frames about task *key*."""
        with self._lock:
            self._by_key.pop(key, None)

    def control(self, frame: object) -> bool:
        """rt-io: hand *frame* to its task's receiver, if any; False if it is
        not a frame this side takes."""
        if not isinstance(frame, self._takes):
            return False
        with self._lock:
            receiver = self._by_key.get(frame.key)
        if receiver is not None:
            receiver.control(frame)
        return True

    def link_ended(self) -> None:
        """rt-io: tell every receiver the link ended, and route nothing more."""
        with self._lock:
            self._ended = True
            ended, self._by_key = self._by_key, {}
        for receiver in ended.values():
            receiver.link_ended()


@dataclass(frozen=True, slots=True)
class Linked:
    """What the child gets of its run: its end of the link, and the logger
    carried over to it."""

    end: LinkEnd
    carried: Carried

    def endpoint(self) -> Endpoint:
        """In the child: its endpoint of the link, opened on the first call."""
        return open_child(self)[0]


class Crossing:
    """The parent's side of one run: its link, and the endpoint of it here."""

    def __init__(self, lg: Logger, io: IO, relay: Relay, controls: Controls) -> None:
        """Open the run's link on *io*, its control frames going to *controls*."""
        self._io = io
        self._relay = relay
        # The logger as the child rebuilds it, its records going to a sink there
        self._carried = Carried.of(lg)
        self.endpoint, far = _opened(lg, io, controls)
        self._far: LinkEnd | None = far  # the child's end, until it has it
        # What the child gets: its end of the link, and the logger
        self.linked = Linked(far, self._carried)
        # The handles here of the child's own tasks, and the tasks it asked
        # for, which its frames reach
        self.receivers = Receivers((TaskStop, TaskEnd, TaskUnspawned))

    def starting(self) -> contextlib.AbstractContextManager[None]:
        """Context of the child's start: a Chan pickled in it crosses here."""
        return handing(self.endpoint, self.linked)

    def carried(self) -> Carried:
        """The runtime's logger, as the child rebuilds it."""
        return self._carried

    def handed(self) -> None:
        """The child started: release this process's copy of the child's end."""
        if self._far is not None:
            far, self._far = self._far, None
            far.release()

    def stop_child(self) -> None:
        """Tell the child that the task was stopped; never waits."""
        self.endpoint.send_control(Stop())

    def finish(self) -> None:
        """Wait until the child's end closes, every frame it sent handled."""
        self.handed()  # a child that never started: its end goes too
        self.endpoint.finish()

    def close(self) -> None:
        """finish(), then wait up to _DRAIN_WAIT for the child's records."""
        try:
            self.finish()
        finally:
            drained = threading.Event()
            self.after_drained(drained.set)
            drained.wait(_DRAIN_WAIT)

    def after_drained(self, fn: Callable[[], None]) -> None:
        """Call *fn* once the child's records are handled, or after _DRAIN_WAIT."""
        once = _once(fn)
        unshut = self._io.at_shut(once)

        def waited() -> None:
            unshut()
            once()

        timer = self._io.call_at(time.monotonic() + _DRAIN_WAIT, waited)

        def drained() -> None:
            timer.cancel()
            unshut()
            once()

        self._relay.after_drained(drained)


def _once(fn: Callable[[], None]) -> Callable[[], None]:
    """A callable that runs *fn* on its first call only, from any thread."""
    lock = threading.Lock()
    held: Callable[[], None] | None = fn

    def call() -> None:
        nonlocal held
        with lock:
            run, held = held, None
        if run is not None:
            run()

    return call


def _opened(lg: Logger, io: IO, controls: Controls) -> tuple[Endpoint, LinkEnd]:
    """A new link: the endpoint of its near end on *io*, and its far end."""
    near, far = link()
    try:
        return Endpoint(lg, io, near, controls), far
    except BaseException:
        far.release()
        with contextlib.suppress(RuntimeError):  # the endpoint closed it already
            near.release()
        raise


class _Child:
    """The child's side of its run: logger, sink, rt-io, endpoint, stop, controls."""

    lg: Logger | None = None
    sink: _Sink | None = None
    io: IO | None = None
    endpoint: Endpoint | None = None
    stop: StopSignal | None = None
    controls: _ChildControls | None = None


class _Sink:
    """The sink of the child's logger: each record goes out as a Log frame,
    held until the link opens."""

    def __init__(self) -> None:
        # Guards _held and the order of the sends: held records go first
        self._lock = threading.Lock()
        self._held: list[bytes] | None = []  # None once the link opened
        self._endpoint: Endpoint | None = None

    def put_nowait(self, record: logging.LogRecord) -> None:
        """Send *record*, or hold it until the link opens."""
        payload = pickle.dumps(record, pickle.HIGHEST_PROTOCOL)
        with self._lock:
            if self._endpoint is None:
                assert self._held is not None  # None only with an endpoint
                self._held.append(payload)
            else:
                self._endpoint.send_control(Log(payload))

    def opened(self, endpoint: Endpoint) -> None:
        """The link opened: send what was held, then each record as it comes."""
        with self._lock:
            held, self._held = self._held or [], None
            for payload in held:
                endpoint.send_control(Log(payload))
            self._endpoint = endpoint


# Called with an Ask's Answer on rt-io, or with None if the link ended first
Then = Callable[[Answer | None], None]


class _ChildControls:
    """The child's controls: a Stop, or the link ending, stops its task; an
    Answer goes to the function of the Ask of its seq; a Task frame to the
    receiver of the task it names (receivers)."""

    def __init__(self, stop: StopSignal) -> None:
        self._stop = stop
        # What cancels the child's tasks once the stop is set: the child's
        # main sets it (at_child_stop())
        self.on_stop: Callable[[], None] | None = None
        self._lock = threading.Lock()  # guards _asks and _ended
        self._asks: dict[int, Then] = {}
        self._seqs = itertools.count(1)
        self._ended = False
        # The child's tasks the parent holds handles of, and the handles of
        # those the parent runs for it, which the parent's frames reach
        self.receivers = Receivers((TaskStop, TaskEnd, TaskAccepted))

    def control(self, frame: object) -> None:
        """Stop the task on a Stop; hand an Answer to its Ask's function, a
        Task frame to its task's receiver; TypeError, which rt-io logs, for
        any other frame."""
        if isinstance(frame, Stop):
            self._stop_task()
        elif isinstance(frame, Answer):
            with self._lock:
                then = self._asks.pop(frame.seq, None)
            if then is not None:
                then(frame)
        elif not self.receivers.control(frame):
            raise unknown(frame)

    def link_ended(self) -> None:
        """Answer the pending Asks with None, tell the receivers, and stop the
        task."""
        with self._lock:
            self._ended = True
            asks, self._asks = self._asks, {}
        for then in asks.values():
            then(None)
        self.receivers.link_ended()
        self._stop_task()

    @property
    def ended(self) -> bool:
        """True once the link has ended: set before on_stop runs for it."""
        with self._lock:
            return self._ended

    def _stop_task(self) -> None:
        """Set the stop, then cancel the child's tasks."""
        self._stop.set()
        on_stop = self.on_stop
        if on_stop is not None:
            on_stop()

    def ask(self, endpoint: Endpoint, op: str, value: Any, then: Then) -> None:
        """Send an Ask of *op* with *value*, answered to *then*; ClosedError
        if the link has ended."""
        with self._lock:
            if self._ended:
                raise ClosedError("link to the parent ended")
            seq = next(self._seqs)
            self._asks[seq] = then
        endpoint.send_control(
            Ask(seq, op, pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
        )

    def tell(self, endpoint: Endpoint, frame: TaskFrame) -> None:
        """Send *frame*, which asks no answer; ClosedError if the link has ended."""
        with self._lock:
            if self._ended:
                raise ClosedError("link to the parent ended")
        endpoint.send_control(frame)


def child_lg(carried: Carried) -> Logger:
    """In the child: the runtime's logger as carried over, made on first call."""
    if _Child.lg is None:
        _Child.sink = _Sink()
        _Child.lg = carried.rebuilt(_Child.sink)
    return _Child.lg


def open_child(linked: Linked) -> tuple[Endpoint, StopSignal]:
    """In the child: its endpoint and its task's stop, opened on first call."""
    if _Child.endpoint is None:
        end = linked.end
        lg = child_lg(linked.carried)
        stop = StopSignal()
        controls = _ChildControls(stop)
        io = IO(lg)
        io.start()
        try:
            endpoint = Endpoint(lg, io, end, controls)
        except BaseException:
            io.stop()
            raise
        _Child.io, _Child.stop, _Child.endpoint = io, stop, endpoint
        _Child.controls = controls
        if _Child.sink is not None:  # the logger carried over: its records
            _Child.sink.opened(endpoint)
    assert _Child.stop is not None  # set with the endpoint
    return _Child.endpoint, _Child.stop


def at_child_stop(fn: Callable[[], None]) -> None:
    """In the child, its link open: have rt-io call *fn* each time the task
    is told to stop, by a Stop or the link's end."""
    controls = _Child.controls
    assert controls is not None  # open_child() made it
    controls.on_stop = fn


def ask(op: str, value: Any, then: Then) -> None:
    """In the child: ask the parent's runtime *op* with *value*, without
    waiting: *then* is called with the Answer on rt-io, with None if the link
    ends first.

    Raises:
        RuntimeError: Before the link opens.
        ClosedError: If the link has ended.
    """
    endpoint, controls = _Child.endpoint, _Child.controls
    if endpoint is None or controls is None:
        raise RuntimeError("no link to a parent runtime: not in a process task's child")
    controls.ask(endpoint, op, value, then)


def tell(frame: TaskFrame) -> None:
    """In the child, its link open: send the parent's runtime *frame*, which
    asks no answer.

    Raises:
        ClosedError: If the link has ended.
    """
    endpoint, controls = _Child.endpoint, _Child.controls
    assert endpoint is not None and controls is not None  # open_child() made them
    controls.tell(endpoint, frame)


def child_receivers() -> Receivers:
    """In the child, its link open: its receivers of the parent's task frames."""
    controls = _Child.controls
    assert controls is not None  # open_child() made it
    return controls.receivers


def child_endpoint() -> Endpoint:
    """In the child, its link open: its end of the link to the parent."""
    endpoint = _Child.endpoint
    assert endpoint is not None  # open_child() made it
    return endpoint


def child_link_ended() -> bool:
    """In the child: True once its link to the parent has ended."""
    controls = _Child.controls
    assert controls is not None  # open_child() made it
    return controls.ended


def child_io() -> IO:
    """In the child, its link open: the rt-io serving it."""
    io = _Child.io
    assert io is not None  # open_child() made it
    return io


def read_sent() -> None:
    """In the child: return once rt-io has read what the parent sent so far."""
    io = _Child.io
    assert io is not None  # open_child() made it
    read = threading.Event()
    io.call_soon(lambda: io.call_soon(read.set))
    read.wait()


def report_child(payload: bytes) -> None:
    """In the child: send the pickled report, close the link, and stop rt-io."""
    endpoint, io = _Child.endpoint, _Child.io
    assert endpoint is not None and io is not None  # open_child() made them
    endpoint.send_control(Report(payload))
    endpoint.close()
    io.stop()
