# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The main process's side of a FastAPI server's IPC: requests by key."""

from __future__ import annotations

import contextlib
import itertools
import threading
import time
from collections import deque
from collections.abc import Callable, Hashable, Iterator
from typing import Any

from ....log import Logger
from ....runtime import Chan, ChanReply, StopSignal
from ....runtime.chan import ClosedError
from .ipc import Failure, Request

#: Gives the key a request is replied to by
KeyOf = Callable[[Any], Hashable]

# Seconds between the tries, within a recv(), to send what is kept for slow
# clients: nothing signals that a stream's Chan has room again
_RETRY = 0.01

# _take()'s answer for a request it refused; no key is it
_REFUSED: Hashable = object()


class Serial:
    """A KeyOf that issues each request a new key: 1, 2, ..."""

    def __init__(self) -> None:
        self._next = itertools.count(1)

    def __call__(self, request: Any) -> int:
        return next(self._next)


class Inbox:
    """The requests of a FastAPI server's subprocess, each under a key.

    Take requests on one thread; reply() and fail() from any thread but an
    event loop's, never waiting for a client. A route's submit() takes one
    reply; its stream() takes values up to the final one, those its client
    has no room for yet kept here and sent by recv() or flush().

    Example:
        for key, request in server.inbox:
            engine.add(key, request)
        # wherever a value is ready:
        server.inbox.reply(key, chunk, final=False)
    """

    def __init__(self, lg: Logger, requests: Chan[Request], key: KeyOf) -> None:
        self._lg = lg
        self._requests = requests
        self._key = key
        self._lock = threading.Lock()  # guards the dicts, orders each key's sends
        self._calls: dict[Hashable, ChanReply[Any]] = {}  # each submit()'s
        self._streams: dict[Hashable, Chan[Any]] = {}  # each stream()'s
        # Per stream, the (value, final) not sent yet: its Chan was full
        self._kept: dict[Hashable, deque[tuple[Any, bool]]] = {}

    @property
    def pending(self) -> int:
        """Requests taken and not ended."""
        with self._lock:
            return len(self._calls) + len(self._streams)

    def recv(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> tuple[Hashable, Any]:
        """Take the next request and its key, sending what is kept meanwhile.

        Raises:
            TimeoutError: If none came within *timeout*.
            StoppedError: If *stop* was set while waiting.
            ClosedError: Once the Inbox is closed and its requests taken.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            wait = _left(deadline)
            if self.flush() and (wait is None or wait > _RETRY):
                wait = _RETRY
            try:
                request, reply = self._requests.recv(wait, stop=stop)
            except TimeoutError:
                if _left(deadline) == 0:
                    raise
                continue
            key = self._take(request, reply)
            if key is not _REFUSED:
                return key, request

    def __iter__(self) -> Iterator[tuple[Hashable, Any]]:
        """Take requests until the Inbox is closed."""
        while True:
            try:
                yield self.recv()
            except ClosedError:
                return

    def reply(self, key: Hashable, value: Any, *, final: bool = True) -> bool:
        """Reply *value* to the request of *key*; final=False for a stream
        value with more to follow. False, nothing sent, if the request has
        ended: answered, failed, or its stream closed by its route. A
        submit() that gave up is not known here: its reply is dropped there.

        Raises:
            Exception: As pickle.dumps(), for a stream value; it goes on.
        """
        with self._lock:
            call = self._calls.pop(key, None)
            if call is not None:
                _answer(call, value)
                return True
            if key not in self._streams:
                return False
            kept = self._kept.get(key)
            if kept is not None:
                if kept[-1][1]:
                    return False  # its final value is kept: ended
                kept.append((value, final))
                return True
            try:
                if not self._send(key, value, final):
                    self._kept[key] = deque([(value, final)])
            except ClosedError:
                self._forget(key)
                return False
        return True

    def fail(self, key: Hashable, error: Exception) -> bool:
        """End the request of *key* with *error*, raised in its route; False
        if it has ended."""
        return self.reply(key, Failure(error))

    def flush(self) -> bool:
        """Send what is kept that now has room; True if some is still kept."""
        with self._lock:
            for key in list(self._kept):
                self._flush(key)
            return bool(self._kept)

    def close(self) -> None:
        """Take no more requests; recv() ends once those sent are taken."""
        self._requests.close()

    def _take(self, request: Any, reply: ChanReply[Any] | Chan[Any]) -> Hashable:
        """Register *reply* under *request*'s key and return the key;
        _REFUSED, the request failed, if it has none or it is in use."""
        try:
            key = self._key(request)
        except Exception as e:
            self._refuse(reply, "request refused: no reply key", e)
            return _REFUSED
        with self._lock:
            if key not in self._calls and key not in self._streams:
                if isinstance(reply, ChanReply):
                    self._calls[key] = reply
                else:
                    self._streams[key] = reply
                return key
        in_use = ValueError(f"{key!r} is the key of a request not ended")
        self._refuse(reply, "request refused: reply key in use", in_use)
        return _REFUSED

    def _refuse(
        self, reply: ChanReply[Any] | Chan[Any], why: str, error: Exception
    ) -> None:
        """Fail the request of *reply*, which was not taken."""
        self._lg.warning(why, extra={"exception": error})
        refused = ValueError(f"{why}: {error}")
        if isinstance(reply, ChanReply):
            reply.fail(refused)
            return
        # Its route gone, or taking no value: the close tells it
        with contextlib.suppress(ClosedError, TimeoutError):
            reply.send(Failure(refused), timeout=0)
        reply.close()

    def _send(self, key: Hashable, value: Any, final: bool) -> bool:
        """Send a stream value without waiting; False if there is no room.
        ClosedError once the route closed the stream."""
        stream = self._streams[key]
        try:
            stream.send(value, timeout=0)
        except TimeoutError:
            return False
        if final:
            self._forget(key)
            stream.close()  # after the value: it arrives first
        return True

    def _flush(self, key: Hashable) -> None:
        """Send what is kept for *key*, in order, while there is room."""
        kept = self._kept[key]
        try:
            while kept and self._send(key, *kept[0]):
                kept.popleft()
        except ClosedError:
            self._forget(key)
        except Exception as e:  # a kept value does not pickle
            self._lg.warning("reply not sent, request ended", extra={"exception": e})
            self._streams[key].close()
            self._forget(key)
        if not kept:
            self._kept.pop(key, None)

    def _forget(self, key: Hashable) -> None:
        self._streams.pop(key, None)
        self._kept.pop(key, None)


def _answer(call: ChanReply[Any], value: Any) -> None:
    """Answer a submit(); one that does not pickle fails it with why."""
    if isinstance(value, Failure):
        call.fail(value.error)
    else:
        call.answer(value)


def _left(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, 0 once passed; None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
