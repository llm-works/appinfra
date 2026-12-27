# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process task's run, between the runtime and its child: the run's link,
the runtime's logger, and the control frames the two send each other over
the link (send_control(), in the link's Control frame).

Control frames:
    Stop     parent -> child the process task was stopped
    Report   child -> parent how the task ended, the child's last frame
    Ask      child -> parent a request to the parent's runtime
    Answer   parent -> child the answer to the Ask of the same seq
    Added    parent -> child a task spawned elsewhere is in a Scope made there

and the Task frames (frames.py), each about one task the run's two sides
share: one the child spawns itself, held by the parent (joined.py), one the
child asks the parent to spawn (remote.py), or one Added (added.py).

The records the child logs do not cross the link: they go on a log socket of
the run's own, in the link's frames (chan/io.py), read by the parent's relay
(relay.py); those its rt-io logs go on the relay's system Chan.

Crossing is the parent's side of one run; the module functions are the
child's side."""

from __future__ import annotations

import contextlib
import itertools
import logging
import pickle
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_args

from ....log import Logger
from ....log.mp.carry import Carried
from ...chan.broker import MAIN
from ...chan.chan import Chan
from ...chan.endpoint import Controls, Endpoint
from ...chan.errors import ClosedError
from ...chan.handing import handing
from ...chan.io import IO, MAX_FRAME, framed, tune
from ...chan.link import Handing, LinkEnd, link
from ...chan.peers import Peers
from ...chan.stop import StopSignal
from ...relay import Relay
from ..cancel.timeout import TimeoutContext
from ..kind import TaskKind
from ..sent import SentClass
from .frames import (
    Receivers,
    TaskAccepted,
    TaskEnd,
    TaskFrame,
    TaskStop,
    TaskUnspawned,
    unknown,
)


@dataclass(frozen=True, slots=True)
class Stop:
    """Parent -> child: the task was stopped; the child cancels its own, as
    beneath *ctx*, the cancel that reached the task, its seconds those left;
    None: stopped without one."""

    ctx: TimeoutContext | None


@dataclass(frozen=True, slots=True)
class Report:
    """Child -> parent: how the task ended, pickled; the child's last frame."""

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
class Added:
    """Parent -> child: task *key*, which task *by* spawned in another
    process, is in the Scope of the child's that *by* is in, as an object of
    *task_type*; in one that task *owner* made in there, if that is a task of
    the Scope's. Sent before the task is launched."""

    key: int
    by: int
    name: str | None
    kind: TaskKind
    task_type: SentClass
    owner: int | None = None


# The frames each way: the parent sends only ToChild (Crossing.send), the
# child only ToParent (_to_parent)
ToChild = Stop | Answer | Added | TaskStop | TaskEnd | TaskAccepted
ToParent = Report | Ask | TaskStop | TaskEnd | TaskUnspawned


def _task_frames(frames: Any) -> tuple[type[TaskFrame], ...]:
    """The Task frames of the union *frames*: what a side's Receivers takes."""
    return tuple(f for f in get_args(frames) if issubclass(f, TaskFrame))


@dataclass(frozen=True, slots=True)
class Linked:
    """What the child gets of its run: its end of the link, the logger carried
    over to it, its end of the log socket, and the id at the parent of the
    relay's system Chan."""

    end: LinkEnd
    carried: Carried
    log: socket.socket
    system_id: int
    me: int  # the child's id among its runtime's processes (Peers)
    wire: str  # the name of the wire of the runtime's links (Peers)

    def endpoint(self) -> Endpoint:
        """In the child: its endpoint of the link, opened on the first call."""
        return open_child(self)[0]


@dataclass(frozen=True, slots=True)
class LinkSide:
    """One side of a run's link, as the tasks on it use it: its rt-io, its
    endpoint, what sends a task's end (dropped once the link has ended, never
    raising), and its receivers of the other side's Task frames."""

    io: IO
    endpoint: Endpoint
    send: Callable[[TaskEnd, Handing], None]
    receivers: Receivers


class Crossing:
    """The parent's side of one run: its link, and the endpoint of it here."""

    def __init__(
        self,
        lg: Logger,
        io: IO,
        relay: Relay,
        controls: Controls,
        log_buffer: int,
        peers: Peers,
        me: int,
    ) -> None:
        """Open the run's link on *io*, its control frames going to *controls*,
        a link of *peers* to a new child numbered *me*; and its log socket, of
        *log_buffer* bytes."""
        self._io = io
        self._relay = relay
        # The logger as the child rebuilds it, its records going to a sink there
        self._carried = Carried.of(lg)
        # The run's log socket: this end until the relay reads it, and the
        # child's until it has it
        log, far_log = _log_socket(log_buffer)
        try:
            self.endpoint, far = _opened(lg, io, controls, peers, me)
        except BaseException:
            log.close()
            far_log.close()
            raise
        self._log: socket.socket | None = log
        self._log_buffer = log_buffer
        self._far: LinkEnd | None = far  # the child's end, until it has it
        self._far_log: socket.socket | None = far_log
        system_id = self.endpoint.home.register(relay.system)
        self.linked = Linked(far, self._carried, far_log, system_id, me, peers.wire)
        # The handles here of the child's own tasks, and the tasks it asked
        # for, which its frames reach
        self.receivers = Receivers(_task_frames(ToParent))
        # Sends drop frames once the link has ended, never raising
        self.side = LinkSide(io, self.endpoint, self.send, self.receivers)

    def send(self, frame: ToChild, handing: Handing = Handing()) -> None:
        """Send the child *frame*, never waiting; dropped, handing nothing on,
        once the link has ended."""
        self.endpoint.send_control(frame, handing)

    def starting(self) -> contextlib.AbstractContextManager[None]:
        """Context of the child's start: a Chan pickled in it crosses here."""
        return handing(self.endpoint, self.linked)

    def carried(self) -> Carried:
        """The runtime's logger, as the child rebuilds it."""
        return self._carried

    def handed(self) -> None:
        """The child started: release this process's copies of the child's
        ends, of the link and of the log socket."""
        if self._far is not None:
            far, self._far = self._far, None
            far.release()
        if self._far_log is not None:
            far_log, self._far_log = self._far_log, None
            far_log.close()

    def watch_log(self, on_end: Callable[[], None]) -> None:
        """Have the relay handle the child's records until its log socket
        ends, then call *on_end* on the relay's thread; once.

        Raises:
            ClosedError: If the relay's thread has died; *on_end* is then
                never called.
        """
        log, self._log = self._log, None
        if log is not None:
            self._relay.watch(log, self._log_buffer, on_end)

    def stop_child(self, ctx: TimeoutContext | None) -> None:
        """Tell the child that the task was stopped, by *ctx*; never waits."""
        self.send(Stop(ctx))

    def close(self) -> None:
        """Close this side of the link now; never waits."""
        self.handed()  # a child that never started: its ends go too
        if self._log is not None:  # never watched: no child writes to it
            log, self._log = self._log, None
            log.close()
        self.endpoint.close()


def _log_socket(buffer: int) -> tuple[socket.socket, socket.socket]:
    """A run's log socket: the end the relay reads, tuned to *buffer* bytes
    as it watches it, and the child's, tuned here as the OS allows."""
    near, far = socket.socketpair()
    tune(far, buffer)
    return near, far


def _opened(
    lg: Logger, io: IO, controls: Controls, peers: Peers, child: int
) -> tuple[Endpoint, LinkEnd]:
    """A new link to *child*: the endpoint of its near end on *io*, and its
    far end."""
    near, far = link()
    try:
        return Endpoint(lg, io, near, controls, peers, child), far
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
    peers: Peers | None = None
    stop: StopSignal | None = None
    controls: _ChildControls | None = None


class _Sink:
    """The sink of the child's logger: each record is written to the run's log
    socket, waiting while it is full; one logged on rt-io, which must not wait,
    is posted to the relay's system Chan. Records are held until the link
    opens, and dropped once the socket is closed or the parent has gone."""

    def __init__(self) -> None:
        # Guards _held, _sock and the order of the writes: held records go first
        self._lock = threading.Lock()
        self._held: list[bytes] | None = []  # None once opened or closed
        self._sock: socket.socket | None = None  # None again once closed
        # Set once opened, the system Chan first: put() reads them unlocked
        self._system: Chan[bytes] | None = None
        self._io: IO | None = None

    def put(self, record: logging.LogRecord) -> None:
        """Write *record*, waiting for room; on rt-io, post it; before the
        link opens, hold it. ValueError if it is longer than a frame."""
        payload = pickle.dumps(record, pickle.HIGHEST_PROTOCOL)
        if len(payload) > MAX_FRAME:  # the parent would end the socket at it
            raise ValueError(f"log record of {len(payload)} bytes exceeds {MAX_FRAME}")
        io = self._io
        if io is not None and io.on_thread():
            _post(self._system, payload)
            return
        with self._lock:
            if self._held is not None:
                self._held.append(payload)
            else:
                self._write(payload)

    def opened(self, sock: socket.socket, system: Chan[bytes], io: IO) -> None:
        """The link opened: write what was held, then each record as it comes;
        rt-io's go to *system*."""
        sock.setblocking(True)
        with self._lock:
            if self._held is None:  # closed first
                sock.close()
                return
            held, self._held = self._held, None
            self._sock, self._system = sock, system
            # Before the held records' write, which may wait: rt-io's are
            # posted from now on, never queued behind it
            self._io = io
            for payload in held:
                self._write(payload)

    def close(self) -> None:
        """Close the log socket: the parent handles what was written, then
        sees its end. Records logged after are dropped."""
        with self._lock:
            sock, self._sock = self._sock, None
            self._held = None
        if sock is not None:
            sock.close()

    def _write(self, payload: bytes) -> None:
        """Write *payload*, under the lock; the socket is dropped once the
        parent has gone."""
        sock = self._sock
        if sock is None:
            return
        try:
            sock.sendall(framed(payload))
        except OSError:  # the parent's end is closed: nothing reads the records
            self._sock = None
            sock.close()


def _post(system: Chan[bytes] | None, payload: bytes) -> None:
    """Post *payload* to the relay's system Chan; dropped once the link has
    ended."""
    if system is not None:
        with contextlib.suppress(ClosedError):
            system.post(payload)


# Called with an Ask's Answer on rt-io, or with None if the link ended first
Then = Callable[[Answer | None], None]


class _ChildControls:
    """The child's controls: a Stop, or the link ending, stops its task; an
    Answer goes to the function of the Ask of its seq; an Added to the child's
    runtime; a Task frame to the receiver of the task it names (receivers)."""

    def __init__(self, stop: StopSignal) -> None:
        self._stop = stop
        # What cancels the child's tasks once the stop is set, with the
        # Stop's cancel: the child's main sets it (at_stop()); _kept, for it,
        # that of the first Stop to come before then, in a tuple as it may
        # be None
        self._on_stop: Callable[[TimeoutContext | None], None] | None = None
        self._kept: tuple[TimeoutContext | None] | None = None
        self._lock = threading.Lock()  # guards the above, _asks and _ended
        self._asks: dict[int, Then] = {}
        self._seqs = itertools.count(1)
        self._ended = False
        # What holds an Added: set as the child's runtime is made, which comes
        # before any, as each names a task of that runtime
        self.on_added: Callable[[Added], None] | None = None
        # The child's tasks the parent holds handles of, and the handles of
        # those the parent runs for it, which the parent's frames reach
        self.receivers = Receivers(_task_frames(ToChild))

    def control(self, frame: object) -> None:
        """Stop the task on a Stop; hand an Answer to its Ask's function, an
        Added to on_added, a Task frame to its task's receiver; TypeError,
        which rt-io logs, for any other frame."""
        if isinstance(frame, Stop):
            self._stop_task(frame.ctx)
        elif isinstance(frame, Answer):
            with self._lock:
                then = self._asks.pop(frame.seq, None)
            if then is not None:
                then(frame)
        elif isinstance(frame, Added) and self.on_added is not None:
            self.on_added(frame)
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
        self._stop_task(None)

    @property
    def ended(self) -> bool:
        """True once the link has ended: set before _on_stop runs for it."""
        with self._lock:
            return self._ended

    def _stop_task(self, ctx: TimeoutContext | None) -> None:
        """Set the stop, then cancel the child's tasks, as beneath *ctx*; kept
        for at_stop() if nothing does that yet."""
        self._stop.set()
        with self._lock:
            on_stop = self._on_stop
            if on_stop is None and self._kept is None:
                self._kept = (ctx,)
        if on_stop is not None:
            on_stop(ctx)

    def at_stop(self, fn: Callable[[TimeoutContext | None], None]) -> None:
        """Have *fn* cancel the child's tasks at each stop from now on, and
        at once for one that came before: on this thread, so that call may
        overlap or follow one of rt-io's."""
        with self._lock:
            self._on_stop, kept = fn, self._kept
        if kept is not None:
            fn(*kept)

    def ask(
        self, endpoint: Endpoint, op: str, value: Any, then: Then, handing: Handing
    ) -> None:
        """Send an Ask of *op* with *value*, answered to *then*, and what its
        encodings handed over; ClosedError if the link has ended."""
        with self._lock:
            if self._ended:
                raise ClosedError("link to the parent ended")
            seq = next(self._seqs)
            self._asks[seq] = then
        asked = Ask(seq, op, pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
        _to_parent(endpoint, asked, handing)

    def tell(self, endpoint: Endpoint, frame: ToParent, handing: Handing) -> None:
        """Send *frame*, which asks no answer, and what its encodings handed
        over; ClosedError if the link has ended."""
        with self._lock:
            if self._ended:
                raise ClosedError("link to the parent ended")
        _to_parent(endpoint, frame, handing)


def _to_parent(
    endpoint: Endpoint, frame: ToParent, handing: Handing = Handing()
) -> None:
    """In the child: send the parent *frame*, never waiting; what *handing*
    hands on goes once the frame is written."""
    endpoint.send_control(frame, handing)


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
        peers = Peers(lg, io, linked.me, linked.wire)
        try:
            endpoint = Endpoint(lg, io, end, controls, peers, MAIN, fds=True)
        except BaseException:
            io.stop()
            raise
        _Child.io, _Child.stop, _Child.endpoint = io, stop, endpoint
        _Child.peers = peers
        _Child.controls = controls
        if _Child.sink is not None:  # the logger carried over: its records
            system = endpoint.proxy(linked.system_id, False)
            _Child.sink.opened(linked.log, system, io)
    assert _Child.stop is not None  # set with the endpoint
    return _Child.endpoint, _Child.stop


def at_child_stop(fn: Callable[[TimeoutContext | None], None]) -> None:
    """In the child, its link open: have rt-io call *fn* each time the task
    is told to stop, with a Stop's cancel, or None on the link's end; for a
    stop that came first, called at once on this thread instead
    (_ChildControls.at_stop())."""
    controls = _Child.controls
    assert controls is not None  # open_child() made it
    controls.at_stop(fn)


def at_child_added(fn: Callable[[Added], None]) -> None:
    """In the child, its link open: have rt-io call *fn* with each Added."""
    controls = _Child.controls
    assert controls is not None  # open_child() made it
    controls.on_added = fn


def ask(op: str, value: Any, then: Then, handing: Handing = Handing()) -> None:
    """In the child: ask the parent's runtime *op* with *value*, without
    waiting: *then* is called with the Answer on rt-io, with None if the link
    ends first. *handing*: what the encodings in *value* handed over
    (encode_handed()), handed on once the Ask is written.

    Raises:
        RuntimeError: Before the link opens.
        ClosedError: If the link has ended.
    """
    endpoint, controls = _Child.endpoint, _Child.controls
    if endpoint is None or controls is None:
        raise RuntimeError("no link to a parent runtime: not in a process task's child")
    controls.ask(endpoint, op, value, then, handing)


def tell(frame: ToParent, handing: Handing = Handing()) -> None:
    """In the child, its link open: send the parent's runtime *frame*, which
    asks no answer; *handing*, as ask()'s.

    Raises:
        ClosedError: If the link has ended.
    """
    endpoint, controls = _Child.endpoint, _Child.controls
    assert endpoint is not None and controls is not None  # open_child() made them
    controls.tell(endpoint, frame, handing)


def child_receivers() -> Receivers:
    """In the child, its link open: its receivers of the parent's task frames."""
    controls = _Child.controls
    assert controls is not None  # open_child() made it
    return controls.receivers


def child_side() -> LinkSide:
    """In the child, its link open: its side of the link, which tells."""
    return LinkSide(child_io(), child_endpoint(), _tell_end, child_receivers())


def _tell_end(end: TaskEnd, handing: Handing) -> None:
    """In the child: tell the parent *end*; dropped, handing nothing on, once
    the link has ended."""
    try:
        tell(end, handing)
    except ClosedError:
        child_endpoint().unsent(handing)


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
    """In the child: return once rt-io has read what the parent sent so far,
    or has ended."""
    io = _Child.io
    assert io is not None  # open_child() made it
    # The second runs a round after the first, past that round's reads
    if io.call_and_wait(_nothing):
        io.call_and_wait(_nothing)


def _nothing() -> None:
    """A call that only marks its place among rt-io's calls."""


def report_child(payload: bytes) -> None:
    """In the child: close its links to other children once what was sent on
    them is written, close the log socket, send the pickled report, flush the
    link, and stop rt-io, which closes it."""
    endpoint, io, peers = _Child.endpoint, _Child.io, _Child.peers
    assert endpoint is not None and io is not None  # open_child() made them
    assert peers is not None  # made with the endpoint
    peers.close_links()
    if _Child.sink is not None:
        _Child.sink.close()
    _to_parent(endpoint, Report(payload))
    endpoint.flush()
    io.stop()
