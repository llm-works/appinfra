# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What crosses to a process task's child as the runtime starts it: the run's
link, the runtime's logger, and process Chans in its arguments. The function
and its arguments go to the child as always, pickled by multiprocessing.

Every run has a link, made as it starts: the task's control frames cross it
(Stop to the child; the child's records as Log frames, and its Report, last,
back), beside the frames of the process Chans in the arguments. Such a Chan
pickles, during the start only, as a reference registered at the home of the
run's link, and is rebuilt in the child as a proxy over it. The logger
crosses to every child, as the config of one whose records go back over the
link, to the runtime's relay, which hands them to the runtime logger's
handlers (relay.py).

Multiprocessing rebuilds the arguments before the child's main runs: the
first reference rebuilt there starts the child's rt-io and opens the child's
end of the link on it, which it carries with the logger's config (pickled
once, the others refer to it); else the child's main opens it. The child
makes one logger from the config, whichever needs it first: its link or its
task. Here, the link is served by the runtime's rt-io.

Internal: the process task uses it."""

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
from ..stop import StopToken
from .chan import Chan, _starting
from .endpoint import Controls, Endpoint
from .errors import ClosedError
from .link import Answer, Ask, Control, LinkEnd, Log, Report, Stop, link
from .proxy import _ChanProxy

_RELAYED = (
    "a proxy crosses to a process task only from its Chan's home, not on to "
    "a third process"
)

# Seconds a run's end waits for the child's records to be handled; past it,
# their handling goes on, on the relay's thread
_DRAIN_WAIT = 5.0

# The config of the logger carried over to a child, and that logger's name
Carried = tuple[dict[str, Any], str]

# The child's end of the run's link, with the logger carried over to it
Linked = tuple[LinkEnd, dict[str, Any], str]


class Crossing:
    """The parent's side of one run: the run's link with its endpoint here,
    made with the crossing. Closed when the run ends."""

    def __init__(self, lg: Logger, io: IO, relay: Relay, controls: Controls) -> None:
        """A crossing for the runtime's *lg*: its link served by the
        runtime's *io*, its control frames for *controls*, the child's
        records for the runtime's *relay*. Both ends are closed again if the
        link cannot be opened here."""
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
        """While the child starts on this thread: a process Chan pickled in
        its arguments is referenced through this crossing."""
        _starting.reference = self._reference
        try:
            yield
        finally:
            del _starting.reference

    def carried(self) -> Carried:
        """The runtime's logger, as the child rebuilds it: the config of a
        logger whose records the runtime's logger's handlers get here, and
        its name."""
        return self._carried

    def handed(self) -> None:
        """The child started: it has its end, so this process's copy goes,
        and the child's end closing is seen here as the link ending."""
        if self._far is not None:
            far, self._far = self._far, None
            far.release()

    def stop_child(self) -> None:
        """The task's token stopped: tell the child. A stop callback, on the
        stopping thread: posts, never waits."""
        self.endpoint.send_control(Stop())

    def finish(self) -> None:
        """Wait until the child's end of the link closes, as the child ends,
        every frame it sent handled: its Report among them, last."""
        self.handed()  # a child that never started: its end goes too
        self.endpoint.finish()

    def close(self) -> None:
        """End the run's link once the child has ended, every frame it sent
        handled; then wait for the records it logged to be handled, for
        _DRAIN_WAIT at most. For a child that never started: the run's
        thread waits."""
        try:
            self.finish()
        finally:
            drained = threading.Event()
            self.after_drained(drained.set)
            drained.wait(_DRAIN_WAIT)

    def after_drained(self, fn: Callable[[], None]) -> None:
        """Call *fn*, once, when the records the child logged are handled:
        on the relay's thread, or here; or on rt-io once _DRAIN_WAIT has
        passed, or rt-io ends, whichever comes first. None is dropped however
        long their handling takes: past the wait, the relay goes on with
        them. Never waits."""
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
        """The reduction of *chan*: its id at the run's home, with the
        child's end of the link.

        Raises:
            TypeError: For a proxy, which would need relaying through here.
        """
        if isinstance(chan, _ChanProxy):
            raise TypeError(_RELAYED)
        return (_arrived, (self.endpoint.home.register(chan), self.linked))


def _once(fn: Callable[[], None]) -> Callable[[], None]:
    """*fn*, run by the first of the threads that call it; the others
    return at once. Let go of once taken: a caller that comes later, long
    after (a relay stuck on a record), holds nothing of *fn*'s."""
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
    """A link: its near end opened on *io*, and the far end, the child's.
    Both are closed again if the near one cannot be opened."""
    near, far = link()
    try:
        return Endpoint(lg, io, near, controls), far
    except BaseException:
        far.release()
        with contextlib.suppress(RuntimeError):  # the endpoint closed it already
            near.release()
        raise


class _Child:
    """The child's side: the logger carried to it and the sink of its
    records, once made; its end of the run's link, the rt-io serving it, and
    its task's token, once its first Chan arrives or its main opens them.
    One of each per child, as a child runs one call."""

    lg: Logger | None = None
    sink: _Sink | None = None
    io: IO | None = None
    endpoint: Endpoint | None = None
    token: StopToken | None = None
    controls: _ChildControls | None = None


class _Sink:
    """The queue of the child's logger (MPQueueHandler's): each record,
    prepared by the handler, pickled in the thread that logs and sent as a
    Log frame on the run's link; held until the link opens (rt-io's own
    records can come first). A record that cannot be pickled raises here,
    reported by the handler as any record it fails to emit."""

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
        """The link opened: send what was held, then each record as it
        comes."""
        with self._lock:
            held, self._held = self._held or [], None
            for payload in held:
                endpoint.send_control(Log(payload))
            self._endpoint = endpoint


class Asked:
    """An Ask sent to the parent's runtime, its Answer to come: wait() for
    the value it carries."""

    def __init__(self) -> None:
        self._done = threading.Event()
        self._answer: Answer | None = None  # None if the link ended first

    def settle(self, answer: Answer | None) -> None:
        """rt-io: the Answer came, or the link ended first (None)."""
        self._answer = answer
        self._done.set()

    def wait(self) -> Any:
        """The value the Answer carries, once it has come.

        Raises:
            ClosedError: If the link ended first.
            RuntimeError: With the error the parent answered.
        """
        self._done.wait()
        answer = self._answer
        if answer is None:
            raise ClosedError("link to the parent ended")
        if answer.error is not None:
            raise RuntimeError(answer.error)
        return pickle.loads(answer.payload)


class _ChildControls:
    """The child's controls: a Stop, or the link ending (the parent gone),
    stops its task's token; an Answer settles the Ask of its seq. On rt-io:
    the token's callbacks run there."""

    def __init__(self, token: StopToken) -> None:
        self._token = token
        self._lock = threading.Lock()  # guards _asks and _ended
        self._asks: dict[int, Asked] = {}
        self._seqs = itertools.count(1)
        self._ended = False

    def control(self, frame: Control) -> None:
        """Stop the token on a Stop; hand an Answer to its Ask."""
        if isinstance(frame, Stop):
            self._token.stop()
        elif isinstance(frame, Answer):
            with self._lock:
                asked = self._asks.pop(frame.seq, None)
            if asked is not None:
                asked.settle(frame)

    def link_ended(self) -> None:
        """The parent is gone, or the child closed its end: the Asks still
        waiting get no answer, and the token stops."""
        with self._lock:
            self._ended = True
            asks, self._asks = self._asks, {}
        for asked in asks.values():
            asked.settle(None)
        self._token.stop()

    def ask(self, endpoint: Endpoint, op: str, value: Any) -> Asked:
        """Send an Ask of *op* with *value* on *endpoint*, its Answer to come.
        Registered before it is sent, so the link's end settles it however
        late it comes.

        Raises:
            ClosedError: If the link has ended.
        """
        asked = Asked()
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
    """In the child: the runtime's logger as carried over, made from
    *log_config* on the first call, and named *lg_name*; its records go to
    the child's sink, sent on the run's link once it opens."""
    if _Child.lg is None:
        _Child.sink = _Sink()
        config = {**log_config, "queue": _Child.sink}
        _Child.lg = Logger.from_queue_config(config, name=lg_name)
    return _Child.lg


def _arrived(object_id: int, linked: Linked) -> _ChanProxy[Any]:
    """In the child: the proxy of the Chan *object_id* homed at the parent,
    the link opened on the first."""
    endpoint, _ = open_child(linked)
    proxy: _ChanProxy[Any] = endpoint.proxy(object_id)
    return proxy


def open_child(linked: Linked) -> tuple[Endpoint, StopToken]:
    """In the child: its end of the run's link, opened on an rt-io started
    for it, with the logger carried over, and its task's token; on the first
    call, the same after. The rt-io is stopped again if the end cannot be
    opened."""
    if _Child.endpoint is None:
        end, log_config, lg_name = linked
        lg = child_lg(log_config, lg_name)
        token = StopToken()
        controls = _ChildControls(token)
        io = IO(lg)
        io.start()
        try:
            endpoint = Endpoint(lg, io, end, controls)
        except BaseException:
            io.stop()
            raise
        _Child.io, _Child.token, _Child.endpoint = io, token, endpoint
        _Child.controls = controls
        if _Child.sink is not None:  # the logger carried over: its records
            _Child.sink.opened(endpoint)
    assert _Child.token is not None  # set with the endpoint
    return _Child.endpoint, _Child.token


def ask(op: str, value: Any = None) -> Any:
    """In the child: ask the parent's runtime *op* with *value* over the run's
    link, and wait for its answer: the value the parent gives.

    Raises:
        RuntimeError: Before the link opens, or with the error the parent
            answered (an op it does not serve, or one that failed there).
        ClosedError: If the link ends first.
    """
    return ask_soon(op, value).wait()


def ask_soon(op: str, value: Any = None) -> Asked:
    """In the child: send the parent's runtime the Ask *op* with *value*, not
    waiting for its answer: Asked.wait() does.

    Raises:
        RuntimeError: Before the link opens.
        ClosedError: If the link has ended.
    """
    endpoint, controls = _Child.endpoint, _Child.controls
    if endpoint is None or controls is None:
        raise RuntimeError("no link to a parent runtime: not in a process task's child")
    return controls.ask(endpoint, op, value)


def child_io() -> IO:
    """In the child, its link open: the rt-io serving it."""
    io = _Child.io
    assert io is not None  # open_child() made it
    return io


def read_sent() -> None:
    """In the child, its link open: return once rt-io has read what the
    parent sent so far, so a Stop sent before the child started, or the
    parent's end closed, has stopped the token. Two rounds: the first
    registers the link's connection; the call it queues wakes the second,
    whose select sees what the socket holds, handled before that call runs.
    The Stop arrives whole: it is the only frame the parent sends before the
    call runs, written in one piece on a link carrying nothing else."""
    io = _Child.io
    assert io is not None  # open_child() made it
    read = threading.Event()
    io.call_soon(lambda: io.call_soon(read.set))
    read.wait()


def report_child(payload: bytes) -> None:
    """In the child: send the task's report, pickled, last on the link; then
    close the link, once its frames are written, and stop rt-io."""
    endpoint, io = _Child.endpoint, _Child.io
    assert endpoint is not None and io is not None  # open_child() made them
    endpoint.send_control(Report(payload))
    endpoint.close()
    io.stop()
