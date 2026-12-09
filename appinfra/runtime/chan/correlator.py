# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Request and reply over a stream of messages that cannot carry a Chan: each
reply found by a key it shares with its request (a Correlation Identifier)."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Hashable, Iterator
from typing import Generic, TypeVar

from ..deadline import _deadline, _left
from ..errors import StoppedError
from .chan import Chan, _check_valid
from .errors import ClosedError, ResponseError
from .waiter import StopLike

M = TypeVar("M")


class Correlator(Generic[M]):
    """Routes one stream of messages to the calls waiting on them.

    The caller owns the transport: *send(message, timeout)* puts a message on
    it, and whatever reads it hands each arrival to deliver(). A message whose
    key a submit() or stream() waits on goes to that call; any other goes to
    the inbox that recv() reads. *key* gives a message's correlation key,
    *failed* tells a reply that reports a failure, *final* a stream's last
    chunk.
    """

    def __init__(
        self,
        send: Callable[[M, float | None], None],
        *,
        key: Callable[[M], Hashable],
        failed: Callable[[M], bool],
        final: Callable[[M], bool],
    ) -> None:
        """*key* gives a message's key; *failed* and *final* test a reply."""
        self._send = send
        self._key = key
        self._failed = failed
        self._final = final
        self._inbox: Chan[M] = Chan(None)
        self._routes: dict[Hashable, Chan[M]] = {}
        self._lock = threading.Lock()
        self._closed = False

    def deliver(self, message: M) -> None:
        """Route an arrived message; never waits. After close() it is dropped."""
        with self._lock:
            route = self._routes.get(self._key(message), self._inbox)
            with contextlib.suppress(ClosedError):
                route.send(message, timeout=0)

    def submit(
        self, request: M, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> M:
        """Send *request* and return the reply with its key; *timeout* bounds
        the send and the wait together.

        Raises:
            TimeoutError: No reply in time; one arriving later goes to recv().
            StoppedError: If *stop* is set while waiting for the reply; one
                arriving later goes to recv() too.
            ResponseError: The reply is a failure.
            ClosedError: The Correlator is closed, before or during the wait.
            ValueError: A call already waits on the request's key.
        """
        _check_valid(timeout)  # before the deadline, which would clamp it to 0
        deadline = _deadline(timeout)
        key, route = self._enter(request)  # its key function's time counts too
        try:
            self._send(request, _left(deadline))
            return self._wait(key, route, _left(deadline), stop)
        finally:
            self._leave(key, route)

    def stream(
        self, request: M, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> Iterator[M]:
        """Send *request* and yield the chunks with its key, up to the final one.

        *timeout* bounds the send and the wait for each chunk. Nothing is sent
        before the first chunk is asked for. Raises as submit().
        """
        _check_valid(timeout)
        key, route = self._enter(request)
        try:
            self._send(request, timeout)
            while True:
                chunk = self._wait(key, route, timeout, stop)
                yield chunk
                if self._final(chunk):
                    return
        finally:
            self._leave(key, route)

    def recv(self, timeout: float | None = None, *, stop: StopLike | None = None) -> M:
        """The next message no call waits on.

        Raises:
            TimeoutError: None in time.
            StoppedError: If *stop* is set while waiting.
            ClosedError: Closed and drained.
        """
        return self._inbox.recv(timeout, stop=stop)

    def send(self, message: M, timeout: float | None = None) -> None:
        """Put *message* on the transport, a reply to the peer's request say."""
        self._send(message, timeout)

    def close(self) -> None:
        """Fail the waiting calls and any after; recv() drains the inbox, then
        fails. Idempotent; the transport stays the caller's to close."""
        with self._lock:
            self._closed = True
            self._inbox.close()
            for route in self._routes.values():
                route.close()

    def _enter(self, request: M) -> tuple[Hashable, Chan[M]]:
        """Register the route of *request*; its key and the route."""
        key = self._key(request)
        with self._lock:
            if self._closed:
                raise ClosedError("correlator is closed")
            if key in self._routes:
                raise ValueError(f"a call already waits on {key!r}")
            route: Chan[M] = Chan(None)
            self._routes[key] = route
            return key, route

    def _wait(
        self,
        key: Hashable,
        route: Chan[M],
        timeout: float | None,
        stop: StopLike | None,
    ) -> M:
        """The next message on *route*; ResponseError if it is a failure."""
        try:
            return self._checked(route.recv(timeout, stop=stop))
        except (TimeoutError, StoppedError):
            with self._lock:
                if len(route) == 0:
                    self._drop(key, route)
                    raise
            return self._checked(route.recv(timeout=0))  # came as the wait ended

    def _leave(self, key: Hashable, route: Chan[M]) -> None:
        with self._lock:
            self._drop(key, route)

    def _drop(self, key: Hashable, route: Chan[M]) -> None:
        """Remove *route* under *key*, if it is still the one there."""
        if self._routes.get(key) is route:
            del self._routes[key]

    def _checked(self, reply: M) -> M:
        if self._failed(reply):
            raise ResponseError(reply)
        return reply
