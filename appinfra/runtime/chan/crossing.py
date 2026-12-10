# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What crosses to a process task's child as the runtime starts it: the run's
link, the runtime's logger, and the Chans in its arguments.

Crossing is the parent's side of one run; the module functions are the
child's side. A Chan in the arguments is rebuilt in the child as a proxy."""

from __future__ import annotations

import contextlib
import itertools
import logging
import pickle
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from ...log import Logger
from ..io import IO
from ..relay import Relay
from ..stop import StopSignal
from .chan import Chan, _starting
from .endpoint import Controls, Endpoint
from .errors import ClosedError
from .link import Answer, Ask, Control, LinkEnd, Log, Report, Stop, link
from .proxy import _ChanProxy
from .waiter import check_off_io

# Seconds a run's end waits for the child's records to be handled; past it,
# their handling goes on, on the relay's thread
_DRAIN_WAIT = 5.0

# The config of the logger carried over to a child, and that logger's name
Carried = tuple[dict[str, Any], str]

# The child's end of the run's link, with the logger carried over to it
Linked = tuple[LinkEnd, dict[str, Any], str]


class Crossing:
    """The parent's side of one run: its link, and the endpoint of it here."""

    def __init__(self, lg: Logger, io: IO, relay: Relay, controls: Controls) -> None:
        """Open the run's link on *io*, its control frames going to *controls*."""
        self._io = io
        self._relay = relay
        # The logger as the child rebuilds it; its queue is the child's own
        self._carried: Carried = (lg.queue_config(None), lg.name)
        self.endpoint, far = _opened(lg, io, controls)
        self._far: LinkEnd | None = far  # the child's end, until it has it
        # What the child gets: its end of the link, and the logger
        self.linked: Linked = (far, *self._carried)

    @contextlib.contextmanager
    def starting(self) -> Iterator[None]:
        """Context of the child's start: a Chan pickled in it crosses here."""
        _starting.reference = self._reference
        try:
            yield
        finally:
            del _starting.reference

    def carried(self) -> Carried:
        """The config and name of the runtime's logger, as the child rebuilds it."""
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

    def _reference(self, chan: Chan[Any]) -> tuple[Any, ...]:
        """The reduction of *chan* for the child. A proxy, of another link,
        crosses as a Chan homed here, its calls relayed (relay.py)."""
        return (_arrived, (self.endpoint.home.register(chan), self.linked))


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
    """The queue of the child's logger: each record goes out as a Log frame,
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


class Asked:
    """An Ask sent to the parent's runtime: wait() gives its Answer's value."""

    def __init__(self, then: Callable[[Answer | None], None] | None = None) -> None:
        """An Ask not yet answered; *then* is called with its Answer, on rt-io."""
        self._done = threading.Event()
        self._answer: Answer | None = None  # None if the link ended first
        self._then = then

    def settle(self, answer: Answer | None) -> None:
        """Set the Answer, or None if the link ended first; called on rt-io."""
        self._answer = answer
        self._done.set()
        if self._then is not None:
            self._then(answer)

    def wait(self) -> Any:
        """The value the Answer carries, once it has come.

        Raises:
            ClosedError: If the link ended first.
            RuntimeError: With the error the parent answered.
        """
        if not self._done.is_set():
            check_off_io("waiting for the parent runtime's answer")
            self._done.wait()
        answer = self._answer
        if answer is None:
            raise ClosedError("link to the parent ended")
        if answer.error is not None:
            raise RuntimeError(answer.error)
        return pickle.loads(answer.payload)


class _ChildControls:
    """The child's controls: a Stop, or the link ending, stops its task; an
    Answer settles the Ask of its seq."""

    def __init__(self, stop: StopSignal) -> None:
        self._stop = stop
        # What cancels the child's tasks once the stop is set: the child's
        # main sets it (at_child_stop())
        self.on_stop: Callable[[], None] | None = None
        self._lock = threading.Lock()  # guards _asks and _ended
        self._asks: dict[int, Asked] = {}
        self._seqs = itertools.count(1)
        self._ended = False

    def control(self, frame: Control) -> None:
        """Stop the task on a Stop; hand an Answer to its Ask."""
        if isinstance(frame, Stop):
            self._stop_task()
        elif isinstance(frame, Answer):
            with self._lock:
                asked = self._asks.pop(frame.seq, None)
            if asked is not None:
                asked.settle(frame)

    def link_ended(self) -> None:
        """Settle the waiting Asks with no answer, and stop the task."""
        with self._lock:
            self._ended = True
            asks, self._asks = self._asks, {}
        for asked in asks.values():
            asked.settle(None)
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

    def ask(self, endpoint: Endpoint, op: str, value: Any, asked: Asked) -> Asked:
        """Send *asked*, an Ask of *op* with *value*; ClosedError if the link
        has ended."""
        with self._lock:
            if self._ended:
                raise ClosedError("link to the parent ended")
            seq = next(self._seqs)
            self._asks[seq] = asked
        endpoint.send_control(
            Ask(seq, op, pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
        )
        return asked


def child_lg(log_config: dict[str, Any], lg_name: str) -> Logger:
    """In the child: the runtime's logger as carried over, made on first call."""
    if _Child.lg is None:
        _Child.sink = _Sink()
        config = {**log_config, "queue": _Child.sink}
        _Child.lg = Logger.from_queue_config(config, name=lg_name)
    return _Child.lg


def _arrived(object_id: int, linked: Linked) -> _ChanProxy[Any]:
    """In the child: the proxy of the Chan *object_id* homed at the parent."""
    endpoint, _ = open_child(linked)
    proxy: _ChanProxy[Any] = endpoint.proxy(object_id)
    return proxy


def open_child(linked: Linked) -> tuple[Endpoint, StopSignal]:
    """In the child: its endpoint and its task's stop, opened on first call."""
    if _Child.endpoint is None:
        end, log_config, lg_name = linked
        lg = child_lg(log_config, lg_name)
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


def ask(op: str, value: Any = None) -> Any:
    """In the child: ask the parent's runtime *op* with *value*; its answer.

    Raises:
        RuntimeError: Before the link opens, or with the error the parent
            answered.
        ClosedError: If the link ends first.
    """
    return ask_soon(op, value).wait()


def ask_soon(
    op: str, value: Any = None, then: Callable[[Answer | None], None] | None = None
) -> Asked:
    """In the child: ask() without waiting; Asked.wait() gives the answer, and
    *then* is called with the Answer on rt-io, with None if the link ends first.

    Raises:
        RuntimeError: Before the link opens.
        ClosedError: If the link has ended.
    """
    endpoint, controls = _Child.endpoint, _Child.controls
    if endpoint is None or controls is None:
        raise RuntimeError("no link to a parent runtime: not in a process task's child")
    return controls.ask(endpoint, op, value, Asked(then))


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
