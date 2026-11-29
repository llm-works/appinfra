# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What crosses to a process task's child as the runtime starts it: the run's
link, the runtime's logger, and process Chans in its arguments. The function
and its arguments go to the child as always, pickled by multiprocessing.

Every run has a link, made as it starts: the task's control frames cross it
(Stop to the child, the child's Report back, last), beside the frames of the
process Chans in the arguments. Such a Chan pickles, during the start only,
as a reference registered at the home of the run's link, and is rebuilt in
the child as a proxy over it. The logger crosses to every child, as the
config of one whose records the runtime's logger emits here.

Multiprocessing rebuilds the arguments before the child's main runs: the
first reference rebuilt there starts the child's rt-io and opens the child's
end of the link on it, which it carries with the logger's config (pickled
once, the others refer to it); else the child's main opens it. The child
makes one logger from the config, whichever needs it first: its link or its
task. Here, the link is served by the runtime's rt-io.

Internal: the process task uses it."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from multiprocessing.context import BaseContext
from typing import Any

from ...log import Logger
from ...log.mp import LogQueueListener
from ..io import IO
from ..stop import StopToken
from .chan import Chan, _starting
from .endpoint import Controls, Endpoint
from .link import Control, LinkEnd, Report, Stop, link
from .proxy import _ChanProxy

_RELAYED = (
    "a proxy crosses to a process task only from its Chan's home, not on to "
    "a third process"
)

# Seconds a run's end waits for the child's records to be handled; past it,
# their handling goes on, and the queue is closed after, on a thread of its own
_DRAIN_WAIT = 5.0

# The config of the logger carried over to a child, and that logger's name
Carried = tuple[dict[str, Any], str]

# The child's end of the run's link, with the logger carried over to it
Linked = tuple[LinkEnd, dict[str, Any], str]


class Crossing:
    """The parent's side of one run: the run's link with its endpoint here,
    and the listener of the child's log records, both made with the crossing.
    Closed when the run ends."""

    def __init__(
        self, lg: Logger, io: IO, ctx: BaseContext, controls: Controls
    ) -> None:
        """A crossing for the runtime's *lg*, into a child of *ctx*: its link
        served by the runtime's *io*, its control frames for *controls*.
        What it opened is closed again if it cannot be made whole."""
        self._lg = lg
        self._ctx = ctx
        self._queue: Any = None  # the child's log records, with their listener
        self._listener: LogQueueListener | None = None
        self._carried = self._carry()
        try:
            self.endpoint, far = _opened(lg, io, controls)
        except BaseException:
            self._close_records()
            raise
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
        logger whose records the runtime's logger emits here, and its name."""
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
        """End the run's link and the forwarding of the child's records,
        once the child has ended. The queue is let go here, and closed
        explicitly, once every record the child sent is handled: none is
        dropped however long their handling takes, and the run's end waits
        on it for _DRAIN_WAIT at most. The crossing can outlive the run (a
        task's error keeps the frame that holds it), and a queue left to the
        cyclic collector frees its semaphores wherever that runs, inside the
        resource tracker too, which refuses the reentrant call."""
        try:
            self.finish()
        finally:
            self._close_records()
            self._listener = self._queue = None

    def _carry(self) -> Carried:
        """Open the queue of the child's records and its listener, before the
        child starts, as the queue reaches it only then; the logger's config
        as the child rebuilds it."""
        self._queue = self._ctx.Queue()
        self._listener = LogQueueListener(self._queue, self._lg)
        self._listener.start()
        return (self._lg.queue_config(self._queue), self._lg.name)

    def _close_records(self) -> None:
        """Stop forwarding the child's records and close their queue, on a
        thread of its own once their handling outlasts _DRAIN_WAIT."""
        if self._listener is not None:
            closer = threading.Thread(
                target=_drain_and_close,
                args=(self._listener, self._queue),
                name="crossing-close",
                daemon=True,
            )
            closer.start()
            closer.join(_DRAIN_WAIT)
        elif self._queue is not None:  # its listener never made: nothing fed it
            self._queue.close()

    def _reference(self, chan: Chan[Any]) -> tuple[Any, ...]:
        """The reduction of *chan*: its id at the run's home, with the
        child's end of the link.

        Raises:
            TypeError: For a proxy, which would need relaying through here.
        """
        if isinstance(chan, _ChanProxy):
            raise TypeError(_RELAYED)
        return (_arrived, (self.endpoint.home.register(chan), self.linked))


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
    """The child's side: the logger carried to it, once made; its end of the
    run's link, the rt-io serving it, and its task's token, once its first
    Chan arrives or its main opens them. One of each per child, as a child
    runs one call."""

    lg: Logger | None = None
    io: IO | None = None
    endpoint: Endpoint | None = None
    token: StopToken | None = None


class _ChildControls:
    """The child's controls: a Stop, or the link ending (the parent gone),
    stops its task's token. On rt-io: the token's callbacks run there."""

    def __init__(self, token: StopToken) -> None:
        self._token = token

    def control(self, frame: Control) -> None:
        """Stop the token on a Stop; nothing else comes to a child."""
        if isinstance(frame, Stop):
            self._token.stop()

    def link_ended(self) -> None:
        """The parent is gone, or the child closed its end: stop the token."""
        self._token.stop()


def _drain_and_close(listener: LogQueueListener, records: Any) -> None:
    """Stop *listener* once it has handled every record queued before its
    sentinel, however long that takes; then close *records* and join its
    feeder. Nothing closes the queue under the listener."""
    listener.stop(timeout=None)
    records.close()
    records.join_thread()


def child_lg(log_config: dict[str, Any], lg_name: str) -> Logger:
    """In the child: the runtime's logger as carried over, made from
    *log_config* on the first call, and named *lg_name*."""
    if _Child.lg is None:
        _Child.lg = Logger.from_queue_config(log_config, name=lg_name)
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
        io = IO(lg)
        io.start()
        try:
            endpoint = Endpoint(lg, io, end, _ChildControls(token))
        except BaseException:
            io.stop()
            raise
        _Child.io, _Child.token, _Child.endpoint = io, token, endpoint
    assert _Child.token is not None  # set with the endpoint
    return _Child.endpoint, _Child.token


def read_sent() -> None:
    """In the child, its link open: return once rt-io has read what the
    parent sent so far, so a Stop sent before the child started, or the
    parent's end closed, has stopped the token. Two rounds: the first
    registers the link's connection; the call it queues wakes the second,
    whose select sees what the socket holds, handled before that call runs."""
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
