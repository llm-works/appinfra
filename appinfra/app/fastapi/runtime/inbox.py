# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The main process's side of a FastAPI server's IPC: each request taken
under a key, and replied to by that key from any thread, without waiting
for its client."""

from __future__ import annotations

import contextlib
import itertools
import threading
import time
from collections import deque
from collections.abc import Callable, Hashable, Iterator
from typing import Any

from ....log import Logger
from ....runtime import Chan, StopSignal
from ....runtime.chan import ClosedError
from .ipc import Failure, Request, Slot

#: Gives the key a request is replied to by
KeyOf = Callable[[Any], Hashable]

# Seconds between the tries, within a recv(), to send the replies kept for
# clients that read slowly: nothing signals that a reply Chan has room again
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

    Take requests on one thread, with recv() or by iterating; reply() and
    fail() from any thread but an event loop's. A reply never waits for a
    client: one to a stream whose client reads slowly is kept here, in
    order, and sent by a later recv() or flush(). Once a request has ended
    (replied to with final, failed, or its client gone) a reply to it
    returns False. A route's submit() takes one reply, whatever its final:
    that reply ends the request, and if the submit() gave up already it is
    dropped in the subprocess, untold.

    Example:
        for key, request in server.inbox:
            engine.add(key, request)
        # wherever a value is ready:
        server.inbox.reply(key, chunk, final=False)
        server.inbox.reply(key, last)
    """

    def __init__(self, lg: Logger, requests: Chan[Request], key: KeyOf) -> None:
        self._lg = lg
        self._requests = requests
        self._key = key
        self._lock = threading.Lock()  # guards the dicts, orders each key's sends
        self._replies: dict[Hashable, Chan[Any]] = {}  # each stream()'s
        self._slots: dict[Hashable, Slot] = {}  # each submit()'s
        # Per key, the (value, final) not sent yet: its reply Chan was full
        self._kept: dict[Hashable, deque[tuple[Any, bool]]] = {}

    @property
    def pending(self) -> int:
        """Requests taken and not ended."""
        with self._lock:
            return len(self._replies) + len(self._slots)

    def recv(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> tuple[Hashable, Any]:
        """Take the next request, waiting up to *timeout* seconds; sends the
        replies kept for slow clients as it waits.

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
        """Send *value* to the request of *key*, and end it; with final=False
        more values follow, as a stream. False, and nothing sent, if that
        request has ended.

        Raises:
            Exception: As pickle.dumps() for *value*; the request goes on.
        """
        with self._lock:
            slot = self._slots.get(key)
            if slot is not None:
                return self._answer(key, slot, value)
            if key not in self._replies:
                return False
            kept = self._kept.get(key)
            if kept is not None:
                if kept[-1][1]:
                    return False  # its final reply is kept: ended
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
        """End the request of *key* with *error*, which its route's submit()
        or stream() raises; *error* must pickle. False if it has ended."""
        return self.reply(key, Failure(error))

    def flush(self) -> bool:
        """Send the kept replies their clients now have room for; True if
        some are still kept. recv() does this as it waits."""
        with self._lock:
            for key in list(self._kept):
                self._flush(key)
            return bool(self._kept)

    def close(self) -> None:
        """Take no more requests: recv() and iteration end once those sent
        are taken. Requests already taken may still be replied to."""
        self._requests.close()

    def _take(self, request: Any, reply: Chan[Any] | Slot) -> Hashable:
        """Register *reply* under *request*'s key, and return it; _REFUSED,
        the request failed, if it has none or a request not ended has it."""
        try:
            key = self._key(request)
        except Exception as e:
            self._refuse(reply, "request refused: no reply key", e)
            return _REFUSED
        with self._lock:
            if key not in self._replies and key not in self._slots:
                if isinstance(reply, Slot):
                    self._slots[key] = reply
                else:
                    self._replies[key] = reply
                return key
        in_use = ValueError(f"{key!r} is the key of a request not ended")
        self._refuse(reply, "request refused: reply key in use", in_use)
        return _REFUSED

    def _refuse(self, reply: Chan[Any] | Slot, why: str, error: Exception) -> None:
        """Fail the request of *reply*, which was not taken."""
        self._lg.warning(why, extra={"exception": error})
        failure = Failure(ValueError(f"{why}: {error}"))
        if isinstance(reply, Slot):
            with contextlib.suppress(ClosedError):  # its run has ended
                reply.replies.post((reply.number, failure))
            return
        # Its route gone, or taking no value: the close tells it
        with contextlib.suppress(ClosedError, TimeoutError):
            reply.send(failure, timeout=0)
        reply.close()

    def _answer(self, key: Hashable, slot: Slot, value: Any) -> bool:
        """Post *value*, the one reply of a submit(), and end its request;
        False if its subprocess run has ended. Raises as pickle.dumps()."""
        try:
            slot.replies.post((slot.number, value))
        except ClosedError:
            del self._slots[key]
            return False
        del self._slots[key]
        return True

    def _send(self, key: Hashable, value: Any, final: bool) -> bool:
        """Send *value* without waiting for room; False if there is none.
        Raises ClosedError if the route closed its reply."""
        reply = self._replies[key]
        try:
            reply.send(value, timeout=0)
        except TimeoutError:
            return False
        if final:
            self._forget(key)
            reply.close()  # after the value: it arrives first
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
            self._replies[key].close()
            self._forget(key)
        if not kept:
            self._kept.pop(key, None)

    def _forget(self, key: Hashable) -> None:
        self._replies.pop(key, None)
        self._kept.pop(key, None)


def _left(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, 0 once passed; None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
