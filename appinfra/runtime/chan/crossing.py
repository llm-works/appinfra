# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What crosses to a process task's child as the runtime starts it: the
runtime's logger, and process Chans in its arguments. The function and its
arguments go to the child as always, pickled by multiprocessing; a process
Chan among them pickles, during that start only, as a reference registered
at the home of a link made for the run, and is rebuilt in the child as a
proxy over it. The logger crosses to every child, as the config of one whose
records the runtime's logger emits here; a start that meets no Chan makes no
link.

Multiprocessing rebuilds the arguments before the child's main runs: the
first reference rebuilt there starts the child's rt-io and opens the child's
end of the link on it, which it carries with the logger's config (pickled
once, the others refer to it). The child makes one logger from the config,
whichever needs it first: its link or its task. Here, the link is served by
the runtime's rt-io.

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
from .chan import Chan, _starting
from .endpoint import Endpoint
from .link import LinkEnd, link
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
_Linked = tuple[LinkEnd, dict[str, Any], str]


class Crossing:
    """The parent's side of one run: the listener of the child's log
    records, made once the logger is carried, and the link with its
    endpoint, made once the start meets a process Chan. Closed when the run
    ends."""

    def __init__(self, lg: Logger, io: IO, ctx: BaseContext) -> None:
        """A crossing for the runtime's *lg*, into a child of *ctx*; its
        link, once made, served by the runtime's *io*."""
        self._lg = lg
        self._io = io
        self._ctx = ctx
        # The link once opened: its endpoint here, and what a reference
        # carries to the child
        self._opened: tuple[Endpoint, _Linked] | None = None
        self._far: LinkEnd | None = None  # the child's end, until it has it
        self._queue: Any = None  # the child's log records, with their listener
        self._listener: LogQueueListener | None = None
        self._carried: Carried | None = None

    @contextlib.contextmanager
    def starting(self) -> Iterator[None]:
        """While the child starts on this thread: a process Chan pickled in
        its arguments is referenced through this crossing."""
        _starting.reference = self._reference
        try:
            yield
        finally:
            del _starting.reference

    def carry(self) -> Carried:
        """The runtime's logger, as the child rebuilds it: the config of a
        logger whose records the runtime's logger emits here, and its name.
        The queue of those records and its listener open on the first call;
        before the child starts, as the queue reaches it only then."""
        if self._carried is None:
            self._queue = self._ctx.Queue()
            self._listener = LogQueueListener(self._queue, self._lg)
            self._listener.start()
            self._carried = (self._lg.queue_config(self._queue), self._lg.name)
        return self._carried

    def handed(self) -> None:
        """The child started: it has its end, so this process's copy goes,
        and the child's end closing is seen here as the link ending."""
        if self._far is not None:
            far, self._far = self._far, None
            far.release()

    def close(self) -> None:
        """End the run's link and the forwarding of the child's records,
        once the child has ended: every frame it sent (a close or a Release
        it posted last) is handled first. The queue is let go here, and
        closed explicitly, once every record the child sent is handled: none
        is dropped however long their handling takes, and the run's end
        waits on it for _DRAIN_WAIT at most. The crossing can outlive the run
        (a task's error keeps the frame that holds it), and a queue left to
        the cyclic collector frees its semaphores wherever that runs, inside
        the resource tracker too, which refuses the reentrant call."""
        try:
            self.handed()  # a child that never started: its end goes too
            if self._opened is not None:
                self._opened[0].finish()
        finally:
            self._close_records()
            self._opened = self._listener = self._queue = self._carried = None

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
        child's end of the link, made on the first.

        Raises:
            TypeError: For a proxy, which would need relaying through here.
        """
        if isinstance(chan, _ChanProxy):
            raise TypeError(_RELAYED)
        endpoint, linked = self._opened or self._open()
        return (_arrived, (endpoint.home.register(chan), linked))

    def _open(self) -> tuple[Endpoint, _Linked]:
        """Make the link, open here, with the logger the child gets."""
        log_config, lg_name = self.carry()
        near, self._far = link()
        linked = (self._far, log_config, lg_name)
        self._opened = (Endpoint(self._lg, self._io, near), linked)
        return self._opened


class _Child:
    """The child's side: the logger carried to it, once made, and its end of
    the run's link with the rt-io serving it, once its first Chan arrives.
    One of each per child, as a child runs one call."""

    lg: Logger | None = None
    io: IO | None = None
    endpoint: Endpoint | None = None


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


def _arrived(object_id: int, linked: _Linked) -> _ChanProxy[Any]:
    """In the child: the proxy of the Chan *object_id* homed at the parent,
    the link opened on the first, on an rt-io started for it, its logger
    carried over."""
    if _Child.endpoint is None:
        end, log_config, lg_name = linked
        _Child.endpoint = _open_child(child_lg(log_config, lg_name), end)
    proxy: _ChanProxy[Any] = _Child.endpoint.proxy(object_id)
    return proxy


def _open_child(lg: Logger, end: LinkEnd) -> Endpoint:
    """In the child: its rt-io started, and *end* opened on it; the rt-io
    stopped again if the end cannot be opened."""
    io = IO(lg)
    io.start()
    try:
        endpoint = Endpoint(lg, io, end)
    except BaseException:
        io.stop()
        raise
    _Child.io = io
    return endpoint


def close_child() -> None:
    """In the child: close its end of the link, if a Chan opened one, then
    stop the rt-io serving it; the frames its proxies posted reach the
    parent first."""
    if _Child.endpoint is not None:
        _Child.endpoint.close()
    if _Child.io is not None:
        _Child.io.stop()
