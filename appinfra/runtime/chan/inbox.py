# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Requests by key, each answered with one value or a stream of them, from any
thread, in any order: Inbox where they are handled, InboxClient where they are
made, in any process."""

from __future__ import annotations

import contextlib
import functools
import itertools
import math
import pickle
import threading
from collections.abc import AsyncIterator, Callable, Hashable, Iterator
from dataclasses import dataclass
from typing import Any

from ...stop import StopLike
from .chan import Chan, _check_may_wait
from .deadline import check_valid, deadline_in, time_left
from .errors import BacklogError, ClosedError
from .latest import Latest
from .link import describe
from .stop import StopSignal
from .waiter import Outcome, Waiter

#: Reads the key a request is answered by from the request
KeyOf = Callable[[Any], Hashable]

# What an answer's frame, (kind, the value pickled), is: a value with more to
# come, the last one, or the error the request failed with. Or, from the caller's
# own process, (_UNSENT, the error the request could not be sent for)
_MORE, _LAST, _FAILED, _UNSENT = range(4)
_Frame = tuple[int, Any]

# A request as sent: its body, the Chan of its answer's frames, and the one its
# caller posts on how many bytes it has read, closed as it leaves. Both are of
# the caller's process, whose end closes them for the handler
_Sent = tuple[Any, Chan[_Frame], Chan[int]]

# Bytes counted for each value on top of its pickle: about what one waiting to
# be read takes in memory besides
_PER_VALUE = 512

# Around a wait for room: its end without any, the time over, the caller gone or
# the request ended, is what the next send() finds
_until_next_send = contextlib.suppress(TimeoutError, ClosedError)


@dataclass(frozen=True)
class InboxConfig:
    """An Inbox's limits, its clients' included.

    Attributes:
        max_unread: Bytes of one request's answer its caller may leave unread
            before the next value finds no room; None for no limit.
        max_pending: Requests each client may have unanswered at once, and
            those of all clients that the handler has not taken yet: more wait
            to be sent.
        response_timeout: Seconds a caller waits for an answer, and between
            two values of a stream, unless it gives its own.
    """

    max_unread: int | None = 16 << 20
    max_pending: int = 100
    response_timeout: float = 60.0

    def __post_init__(self) -> None:
        """ValueError for a limit that is not a positive int, or a timeout
        that is not a positive number."""
        if self.max_unread is not None:
            _check_count("max_unread", self.max_unread)
        _check_count("max_pending", self.max_pending)
        timeout = self.response_timeout
        if isinstance(timeout, bool) or not isinstance(timeout, int | float):
            raise ValueError(f"response_timeout must be a number, not {timeout!r}")
        if not timeout > 0:
            raise ValueError(f"response_timeout must be positive, not {timeout}")


def _check_count(name: str, value: Any) -> None:
    """Raise ValueError unless *value* is a positive int."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, not {value!r}")


class InboxClient:
    """Makes requests of the Inbox it came from, in any process it is handed to.

    submit() returns a request's one answer, stream() yields the values of a
    longer one; asubmit() and astream() are for an event loop. Each raises
    what the handler failed the request with, and:

        RuntimeError: If max_pending requests of this client are unanswered.
        TimeoutError: If no answer, or next value, came within *timeout*, also
            as the Inbox's process ended meanwhile.
        StoppedError: If *stop* was set meanwhile.
        ClosedError: If the Inbox was closed, or its process had ended, before
            the request was sent.
        BacklogError: From a stream read too slowly, after what was sent.
    """

    def __init__(self, requests: Chan[_Sent], config: InboxConfig) -> None:
        """The client of the Inbox taking *requests*: Inbox.client() makes it."""
        self._requests, self._config = requests, config
        self._lock = threading.Lock()  # guards the count
        self._pending = 0

    def __reduce__(self) -> tuple[Any, ...]:
        """A copy in another process counts its own requests."""
        return (InboxClient, (self._requests, self._config))

    @property
    def config(self) -> InboxConfig:
        """The Inbox's config."""
        return self._config

    @property
    def pending_count(self) -> int:
        """This client's requests not answered yet, one whose caller gave up
        included while it may still be on its way; a copy in another process
        counts its own."""
        return self._pending

    def submit(
        self,
        request: Any,
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> Any:
        """Send *request* and return its answer, within *timeout* seconds
        (None: the config's)."""
        wait = self._timeout(timeout)
        _check_may_wait(wait, "submit")
        deadline = deadline_in(wait)
        with self._asking(request) as asked:
            return asked.read(asked.frames.recv(time_left(deadline), stop=stop))[0]

    async def asubmit(
        self,
        request: Any,
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> Any:
        """submit(), awaited."""
        deadline = deadline_in(self._timeout(timeout))
        with self._asking(request) as asked:
            frame = await asked.frames.arecv(time_left(deadline), stop=stop)
            return asked.read(frame)[0]

    def stream(
        self,
        request: Any,
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> Iterator[Any]:
        """Send *request* and yield the values of its answer up to the last,
        each within *timeout* seconds (None: the config's). Closing it early
        tells the handler that its caller is gone."""
        wait = self._timeout(timeout)
        _check_may_wait(wait, "stream")
        deadline = deadline_in(wait)  # the first value's, its request's sending too
        with self._asking(request) as asked:
            last = False
            while not last:
                frame = asked.frames.recv(time_left(deadline), stop=stop)
                value, last = asked.read(frame)
                yield value
                deadline = deadline_in(wait)

    async def astream(
        self,
        request: Any,
        timeout: float | None = None,
        *,
        stop: StopLike | None = None,
    ) -> AsyncIterator[Any]:
        """stream(), awaited; contextlib.aclosing() closes one left early."""
        wait = self._timeout(timeout)
        deadline = deadline_in(wait)
        with self._asking(request) as asked:
            last = False
            while not last:
                frame = await asked.frames.arecv(time_left(deadline), stop=stop)
                value, last = asked.read(frame)
                yield value
                deadline = deadline_in(wait)

    @contextlib.contextmanager
    def _asking(self, request: Any) -> Iterator[_Asked]:
        """Context of one *request*, sent without waiting: its caller waits for
        the answer alone, in this process, whatever state the Inbox's is in.
        RuntimeError over max_pending."""
        most = self._config.max_pending
        with self._lock:
            if self._pending >= most:
                raise RuntimeError(f"max pending requests exceeded ({most})")
            self._pending += 1
        asked, take_back = _Asked(self._config.max_unread), None
        try:
            ended = functools.partial(self._send_ended, asked)
            take_back = self._requests._start_send(asked.sent(request), ended)
            yield asked
        finally:
            asked.leave()
            with self._lock:
                # Still on its way, it takes memory: it counts until that ends
                asked.left = take_back is not None and not asked.settled
                if not asked.left:
                    self._pending -= 1
            if take_back is not None and asked.left:
                take_back()

    def _send_ended(self, asked: _Asked, error: BaseException | None) -> None:
        """*asked* is no longer on its way: sent, or not for *error*, which its
        caller raises."""
        with self._lock:
            asked.settled = True
            if asked.left:
                self._pending -= 1
        if error is not None:
            with contextlib.suppress(ClosedError):  # the caller has left
                asked.frames.post((_UNSENT, error))

    def _timeout(self, timeout: float | None) -> float:
        """*timeout*, or the config's for None."""
        check_valid(timeout)
        return self._config.response_timeout if timeout is None else timeout


class _Asked:
    """A request at its caller."""

    __slots__ = ("frames", "settled", "left", "_progress", "_step", "_read", "_told")

    def __init__(self, max_unread: int | None) -> None:
        self.frames: Chan[_Frame] = Chan(None)
        self.settled = False  # no longer on its way, or answered already
        self.left = False  # by its caller while on its way
        self._progress: Chan[int] = Chan(None)
        # Bytes read before the handler is told again
        self._step = math.inf if max_unread is None else max_unread / 4
        self._read = self._told = 0

    def sent(self, body: Any) -> _Sent:
        """What is sent for a request of *body*."""
        return body, self.frames, self._progress

    def read(self, frame: _Frame) -> tuple[Any, bool]:
        """The value of *frame* and whether it is the last; raises its error."""
        kind, data = frame
        if kind == _UNSENT:
            raise data
        self.settled = True
        self._read += len(data) + _PER_VALUE
        if self._read - self._told >= self._step:
            self._told = self._read
            self._progress.post(self._told)
        try:
            value = pickle.loads(data)
        except Exception as e:  # not to be taken for the handler's error
            raise RuntimeError(f"the answer could not be read: {describe(e)}") from e
        if kind == _FAILED:
            raise value
        return value, kind == _LAST

    def leave(self) -> None:
        """Tell the handler that nobody reads the answer any more."""
        self._progress.close()
        self.frames.close()


class Inbox:
    """Requests of InboxClients, each under a key it is answered by, from any
    thread or event loop, in any order.

    A request ends with its last value or its failure, or as its caller leaves.
    Keys of an application's own must never repeat (a uuid4, say): a late
    answer to an ended request would go to the next one of its key.

    Example:
        inbox = Inbox(InboxConfig())
        rt.spawn(serve, inbox.client())  # calls client.stream(prompt)
        for key, prompt in inbox:
            engine.add(key, prompt)
        # wherever a value is ready:
        inbox.reply(key, token, final=False)
    """

    def __init__(self, config: InboxConfig, key: KeyOf | None = None) -> None:
        """An Inbox with the limits of *config*; *key* reads a request's key
        from it, None issues each a number."""
        self._config = config
        self._key = _serial() if key is None else key
        # Bounded too: a caller that gives up leaves its request here
        self._requests: Chan[_Sent] = Chan(config.max_pending)
        # Guards the answers' changes. rt-io takes it as a caller leaves: only
        # the dict is touched under it, a key's own hash and comparison included
        self._lock = threading.Lock()
        self._answers: dict[Hashable, _Answer] = {}  # each request's not ended

    def client(self) -> InboxClient:
        """A client making requests of this Inbox."""
        return InboxClient(self._requests, self._config)

    @property
    def pending_count(self) -> int:
        """Requests taken and not ended."""
        return len(self._answers)

    def recv(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> tuple[Hashable, Any]:
        """Take the next request: its key and itself. One whose key is another
        pending request's, or cannot be read, fails with a ValueError at its
        caller, and is not given here.

        Raises:
            TimeoutError: If none came within *timeout*.
            StoppedError: If *stop* was set while waiting.
            ClosedError: Once the Inbox is closed and its requests taken.
        """
        check_valid(timeout)
        deadline = deadline_in(timeout)
        while True:
            sent = self._requests.recv(time_left(deadline), stop=stop)
            if (taken := self._take(*sent)) is not None:
                return taken

    async def arecv(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> tuple[Hashable, Any]:
        """recv(), awaited."""
        check_valid(timeout)
        deadline = deadline_in(timeout)
        while True:
            sent = await self._requests.arecv(time_left(deadline), stop=stop)
            if (taken := self._take(*sent)) is not None:
                return taken

    def __iter__(self) -> Iterator[tuple[Hashable, Any]]:
        """Take requests with recv() until the Inbox is closed."""
        with contextlib.suppress(ClosedError):
            while True:
                yield self.recv()

    async def __aiter__(self) -> AsyncIterator[tuple[Hashable, Any]]:
        """Take requests with arecv() until the Inbox is closed."""
        with contextlib.suppress(ClosedError):
            while True:
                yield await self.arecv()

    def reply(
        self,
        key: Hashable,
        value: Any,
        *,
        final: bool = True,
        timeout: float | None = 0,
        stop: StopLike | None = None,
    ) -> bool:
        """Answer the request of *key* with *value*, final=False for one with
        more to come; False if the request has ended.

        With max_unread bytes unread, one with more to come ends the request
        with a BacklogError at its caller, once *timeout* has passed without
        room for it: at once by default.

        Raises:
            TimeoutError: If a *timeout* other than 0 passed so.
            StoppedError: If *stop* was set while waiting; the request goes on.
            Exception: As pickle.dumps() for *value*; the request goes on.
        """
        check_valid(timeout)
        answer = self._answers.get(key)
        if answer is None:
            return False
        frame = _LAST if final else _MORE, _pickled(value)
        deadline = deadline_in(timeout)
        try:
            while (sent := answer.send(frame)) is None:
                if (left := time_left(deadline)) == 0:
                    return answer.cut_off(waited=timeout != 0)
                with _until_next_send:
                    answer.room.wait(answer.has_room, left, stop=stop)
            return sent
        finally:
            self._drop_ended(key, answer)

    async def areply(
        self,
        key: Hashable,
        value: Any,
        *,
        final: bool = True,
        timeout: float | None = 0,
        stop: StopLike | None = None,
    ) -> bool:
        """reply(), its wait for room awaited."""
        check_valid(timeout)
        answer = self._answers.get(key)
        if answer is None:
            return False
        frame = _LAST if final else _MORE, _pickled(value)
        deadline = deadline_in(timeout)
        try:
            while (sent := answer.send(frame)) is None:
                if (left := time_left(deadline)) == 0:
                    return answer.cut_off(waited=timeout != 0)
                with _until_next_send:
                    await answer.room.awaited(answer.has_room, left, stop=stop)
            return sent
        finally:
            self._drop_ended(key, answer)

    def fail(self, key: Hashable, error: Exception) -> bool:
        """End the request of *key* with *error*, raised at its caller after
        what was sent; False if it has ended. In place of an *error* that does
        not pickle, a RuntimeError names it."""
        answer = self._answers.get(key)
        if answer is None:
            return False
        sent = answer.send((_FAILED, _pickled_error(error)))
        self._drop_ended(key, answer)
        return bool(sent)

    def gone(self, key: Hashable) -> StopSignal:
        """The signal set once the caller of *key* has left, or was cut off for
        not reading: work for it can end. Set already if the request ended."""
        answer = self._answers.get(key)
        if answer is not None:
            return answer.gone
        ended = StopSignal()
        ended.set()
        return ended

    def close(self) -> None:
        """Take no more requests; recv() ends once those sent are taken, which
        can still be answered."""
        self._requests.close()

    def _take(
        self, body: Any, frames: Chan[_Frame], progress: Chan[int]
    ) -> tuple[Hashable, Any] | None:
        """The key and *body* of a request, now pending; None for one refused,
        or whose caller is known to have left: of one in another process, that
        may come only after it is given."""
        answer = _Answer(frames, self._config.max_unread)
        try:
            key = self._key(body)
            with self._lock:
                taken = self._answers.setdefault(key, answer) is not answer
        except Exception as e:  # it cannot be read, or is not hashable
            refused = f"no key for the request: {describe(e)}"
            answer.send((_FAILED, _pickled_error(ValueError(refused))))
            return None
        if taken:
            refused = f"another request of key {key!r} is pending"
            answer.send((_FAILED, _pickled_error(ValueError(refused))))
            return None
        answer.follow(progress, lambda: self._drop(key, answer))
        return None if answer.gone.is_set() else (key, body)

    def _drop_ended(self, key: Hashable, answer: _Answer) -> None:
        """_drop() *answer* if it has ended."""
        if answer.ended:
            self._drop(key, answer)

    def _drop(self, key: Hashable, answer: _Answer) -> None:
        """Forget *answer*, not a later request's under the same *key*."""
        with self._lock:
            if self._answers.get(key) is answer:
                del self._answers[key]


class _Answer:
    """A request at its handler: what was sent, and how far its caller is."""

    __slots__ = ("gone", "room", "ended", "_frames", "_max_unread", "_sent", "_lock")

    def __init__(self, frames: Chan[_Frame], max_unread: int | None) -> None:
        self.gone = StopSignal()
        # Bytes the caller has read, as last told: a wait for room is on it.
        # Closed as the caller leaves, or the request ends
        self.room = Latest(0)
        self.ended = False
        self._frames, self._max_unread = frames, max_unread
        self._sent = 0  # bytes
        self._lock = threading.Lock()  # orders the sends; not held in a wait

    def follow(self, progress: Chan[int], on_gone: Callable[[], None]) -> None:
        """Follow the caller by its *progress*; *on_gone* is called once it has
        left, under a channel's lock."""
        follower = _CallerFollower(self, progress, on_gone)
        try:
            progress._feed(follower)
        except ClosedError:  # its process has ended
            follower.settle(Outcome.CLOSED)

    def has_room(self, read: int) -> bool:
        """Whether a value with more to come may go, the caller at *read*."""
        return self._max_unread is None or self._sent - read < self._max_unread

    def send(self, frame: _Frame) -> bool | None:
        """Send *frame*, never waiting; False if the request has ended, None if
        it has no room. The last one needs none."""
        kind, data = frame
        with self._lock:
            if self.ended or self.gone.is_set():
                return False
            if kind == _MORE and not self.has_room(self.room.get()):
                return None
            self._sent += len(data) + _PER_VALUE
            self.ended = kind != _MORE
            sent = self._post(frame)
            if self.ended:
                self.room.close()  # another's reply() may be waiting for it
            return sent

    def cut_off(self, *, waited: bool) -> bool:
        """End the request, which has no room, with a BacklogError; False, or
        TimeoutError if the handler *waited* for room and the caller is there."""
        why = f"answer ended: {self._max_unread} bytes of it unread"
        if not self.send((_FAILED, _pickled(BacklogError(why)))):
            return False
        self.gone.set()
        if waited:
            raise TimeoutError(why)
        return False

    def _post(self, frame: _Frame) -> bool:
        """Post *frame*; False if the caller has left."""
        try:
            self._frames.post(frame)
        except ClosedError:
            self.ended = True
            return False
        return True


class _CallerFollower(Waiter):
    """Hands an _Answer what its caller posts, and the end of that."""

    __slots__ = ("_answer", "_progress", "_on_gone")

    stays = True

    def __init__(
        self, answer: _Answer, progress: Chan[int], on_gone: Callable[[], None]
    ) -> None:
        super().__init__()
        self._answer, self._on_gone = answer, on_gone
        # Held while it follows: a proxy no longer held is released at its home
        self._progress = progress

    def settle(self, outcome: Outcome) -> None:
        """Take a count and stay pending, for the next; or end. Under the lock
        of the Chan, or of the link to its home: takes only leaves."""
        if outcome is Outcome.DONE:
            self._answer.room.set(self.value)
            return
        self.outcome = outcome
        self._answer.gone.set()
        self._answer.room.close()
        self._on_gone()

    def wake(self) -> None:
        """Nothing waits on it."""


def _serial() -> KeyOf:
    """A KeyOf that issues 1, 2, ..."""
    numbers = itertools.count(1)
    return lambda _request: next(numbers)


def _pickled(value: Any) -> bytes:
    """*value* pickled."""
    return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)


def _pickled_error(error: Exception) -> bytes:
    """*error* pickled, or a RuntimeError naming it if it would not arrive."""
    try:
        data = _pickled(error)
        pickle.loads(data)  # one whose __init__ takes other arguments fails here
        return data
    except Exception:
        return _pickled(RuntimeError(describe(error)))
