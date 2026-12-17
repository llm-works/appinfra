# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The main process's side of a FastAPI server's IPC: requests by key."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import pickle
import threading
import time
from collections import deque
from collections.abc import Callable, Hashable, Iterator
from typing import Any

from ....log import Logger
from ....runtime import Chan, ChanReply, StopSignal
from ....runtime.chan import ClosedError
from .ipc import Failure, Final, GaveUp, Request, Run

#: Gives the key a request is replied to by
KeyOf = Callable[[Any], Hashable]

# Seconds between the tries, within a recv(), to send what is kept for slow
# clients: nothing signals that a stream's Chan has room again
_RETRY = 0.01

# _take()'s answer for what it took no request from; no key is it
_SKIPPED: Hashable = object()

# Put on the requests by the first value kept: a recv() waiting with nothing
# kept has no timeout to send it on, and wakes to it
_WAKE = object()


class Serial:
    """A KeyOf that issues each request a new key: 1, 2, ..."""

    def __init__(self) -> None:
        self._next = itertools.count(1)

    def __call__(self, request: Any) -> int:
        return next(self._next)


class Inbox:
    """The requests of a FastAPI server's subprocess, each under a key.

    Made by the Server, as server.inbox; not built directly. Take requests
    on one thread; reply() and fail() from any thread but an event loop's,
    never waiting for a client. A route's submit() takes one
    reply; its stream() takes values up to the final one, those its client
    has no room for yet kept here and sent by recv() or flush(). A request
    ends with its final reply, its failure, its route giving up on it, or the
    end of the subprocess run that sent it. recv(), reply(), fail() and
    flush() raise RuntimeError on an event loop's thread.

    Example:
        for key, request in server.inbox:
            engine.add(key, request)
        # wherever a value is ready:
        server.inbox.reply(key, chunk, final=False)
    """

    def __init__(self, lg: Logger, requests: Chan[Any], key: KeyOf) -> None:
        self._lg = lg
        self._requests = requests
        self._key = key
        self._lock = threading.Lock()  # guards the state, orders each key's sends
        # The latest subprocess run ended: its requests, and earlier runs', are
        # not taken; None: none has
        self._ended: Run | None = None
        self._run_of: dict[Hashable, Run] = {}  # each request's
        self._calls: dict[Hashable, tuple[int, ChanReply[Any]]] = {}  # submit()s
        self._streams: dict[Hashable, Chan[Any]] = {}  # each stream()'s
        # Per stream, the (value, final) not sent yet: its Chan was full
        self._kept: dict[Hashable, deque[tuple[Any, bool]]] = {}
        self._woken = False  # a _WAKE is on the requests, not taken yet

    @property
    def pending_count(self) -> int:
        """Requests taken and not ended."""
        with self._lock:
            return len(self._calls) + len(self._streams)

    def kept(self, key: Hashable) -> int:
        """Values kept for the stream of *key*: its client has no room yet."""
        with self._lock:
            kept = self._kept.get(key)
            return 0 if kept is None else len(kept)

    def recv(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> tuple[Hashable, Any]:
        """Take the next request and its key, sending what is kept meanwhile.

        Raises:
            TimeoutError: If none came within *timeout*.
            StoppedError: If *stop* was set while waiting.
            ClosedError: Once the Inbox is closed and its requests taken.
        """
        _refuse_on_a_loop("recv")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            kept = self.flush()
            wait = _left(deadline)  # after the flush: it takes time too
            if kept and (wait is None or wait > _RETRY):
                wait = _RETRY
            try:
                item = self._requests.recv(wait, stop=stop)
            except TimeoutError:
                if _left(deadline) == 0:
                    raise
                continue
            key = self._take(item)
            if key is not _SKIPPED:
                return key, item[0]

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
        ended. A reply crossing its route's give-up returns True: recv()
        takes the give-up.

        Raises:
            Exception: As pickle.dumps() and pickle.loads(), for a stream
                value, which must pickle on its own, no Chan in it; the
                stream goes on.
        """
        _refuse_on_a_loop("reply")
        with self._lock:
            return self._reply(key, value, final)

    def fail(self, key: Hashable, error: Exception) -> bool:
        """End the request of *key* with *error*, raised in its route; False
        if it has ended. A stream whose *error* does not pickle ends without
        it, its route raising ClosedError."""
        _refuse_on_a_loop("fail")
        with self._lock:
            try:
                return self._reply(key, Failure(error), True)
            except Exception as e:
                self._lg.warning("failure not sent", extra={"exception": e})
                self._end(key)
                return True

    def flush(self) -> bool:
        """Send what is kept that now has room; True if some is still kept."""
        _refuse_on_a_loop("flush")
        with self._lock:
            for key in list(self._kept):
                self._flush(key)
            return bool(self._kept)

    def close(self) -> None:
        """Take no more requests; recv() ends once those sent are taken. Those
        taken can still be replied to: flush() sends what is kept for them."""
        self._requests.close()

    def _end_run(self, run: Run) -> None:
        """End the requests of subprocess run *run*, which ended, and of the
        runs before it: no route waits for them. A later run's stay."""
        with self._lock:
            if self._ended is None or run > self._ended:
                self._ended = run
            for key in [k for k, r in self._run_of.items() if r <= run]:
                self._forget(key)

    def _reply(self, key: Hashable, value: Any, final: bool) -> bool:
        """reply(), under the lock."""
        call = self._calls.get(key)
        if call is None:
            return self._reply_stream(key, value, final)
        self._forget(key)
        _answer(call[1], value)
        return True

    def _reply_stream(self, key: Hashable, value: Any, final: bool) -> bool:
        """reply() to a stream, or to a key not taken, under the lock."""
        if key not in self._streams:
            return False
        kept = self._kept.get(key)
        if kept is not None:
            if kept[-1][1]:
                return False  # its final value is kept: ended
            self._flush(key)  # finds a route gone now, not at the next flush
            if key not in self._streams:
                return False
            kept = self._kept.get(key)
        # The same answer whether it is sent now or kept: plain pickle, which
        # also refuses the Chans a send would carry across; kept, the copy is
        # the value as it is now, as a send takes it
        copy = pickle.loads(pickle.dumps(value))
        if kept is not None:
            kept.append((copy, final))
            return True
        try:
            if not self._send(key, value, final):
                if not self._kept and not self._woken:
                    self._wake()
                self._kept[key] = deque([(copy, final)])
        except ClosedError:
            self._forget(key)
            return False
        return True

    def _take(self, item: Request | GaveUp) -> Hashable:
        """Register a request under its key and return the key; _SKIPPED for
        a give-up, a request of a run that ended, or one refused for having
        no key."""
        if item is _WAKE:
            with self._lock:
                self._woken = False
            return _SKIPPED
        if len(item) == 2:  # a GaveUp
            self._give_up(*item)
            return _SKIPPED
        body, reply, run, ident = item
        try:
            key = self._key(body)
            hash(key)  # one that is not hashable fails this request alone
        except Exception as e:
            self._refuse(reply, "request refused: no reply key", e)
            return _SKIPPED
        with self._lock:
            if self._ended is not None and run <= self._ended:
                return _SKIPPED  # its run has ended
            self._run_of[key] = run
            if isinstance(reply, ChanReply):
                self._calls[key] = (ident, reply)
            else:
                self._streams[key] = reply
            return key

    def _wake(self) -> None:
        """Wake a recv() waiting with nothing kept, once until it takes the
        wake; a full requests Chan wakes it anyway, and a closed one has no
        recv() left to wake."""
        with contextlib.suppress(ClosedError, TimeoutError):
            self._requests.send(_WAKE, timeout=0)
            self._woken = True

    def _give_up(self, run: Run, ident: int) -> None:
        """Forget submit() *ident* of *run*, whose route waits for its reply
        no more."""
        with self._lock:
            for key, (call, _) in self._calls.items():
                if call == ident and self._run_of[key] == run:
                    self._forget(key)
                    return

    def _refuse(
        self, reply: ChanReply[Any] | Chan[Any], why: str, error: Exception
    ) -> None:
        """Fail the request of *reply*, which was not taken."""
        self._lg.warning(why, extra={"exception": error})
        refused = ValueError(f"{why}: {error}")
        if isinstance(reply, ChanReply):
            reply.fail(refused)
            return
        # Its route gone, or taking no value: the close without one tells it
        with contextlib.suppress(ClosedError, TimeoutError):
            reply.send(Failure(refused), timeout=0)
        reply.close()

    def _send(self, key: Hashable, value: Any, final: bool) -> bool:
        """Send a stream value without waiting; False if there is no room.
        ClosedError once the route closed the stream."""
        stream = self._streams[key]
        last = value if isinstance(value, Failure) else Final(value)
        try:
            stream.send(last if final else value, timeout=0)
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
        except Exception as e:  # the send itself failed; kept values pickle
            self._lg.warning("reply not sent, request ended", extra={"exception": e})
            self._end(key)
        if not kept:
            self._kept.pop(key, None)

    def _end(self, key: Hashable) -> None:
        """End the stream of *key* before its final value: its route raises."""
        stream = self._streams.get(key)
        self._forget(key)
        if stream is not None:
            with contextlib.suppress(ClosedError):
                stream.close()

    def _forget(self, key: Hashable) -> None:
        self._run_of.pop(key, None)
        self._calls.pop(key, None)
        self._streams.pop(key, None)
        self._kept.pop(key, None)


def _answer(call: ChanReply[Any], value: Any) -> None:
    """Answer a submit(); one that does not pickle fails it with why."""
    if isinstance(value, Failure):
        call.fail(value.error)
    else:
        call.answer(value)


def _refuse_on_a_loop(call: str) -> None:
    """Refuse Inbox.*call*(), which can block on the subprocess, on a loop."""
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            f"Inbox.{call}() would block the event loop; "
            f"run it with asyncio.to_thread()"
        )


def _left(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, 0 once passed; None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
