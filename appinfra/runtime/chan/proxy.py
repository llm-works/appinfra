# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan as a process other than its home holds it: a proxy whose
every operation is a call to the home, over the link between the two."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol, TypeVar, cast

from ...stop import StopLike
from .chan import Chan, _UnsendableError
from .deadline import check_valid
from .errors import ClosedError
from .link import Token, describe
from .peers import Peers
from .waiter import OnEnd, Waiter, check_off_io

T = TypeVar("T")


class Caller(Protocol):
    """What a proxy needs of this process's end of the link: an Endpoint."""

    peers: Peers  # this process's links
    peer: int  # the process at the other end

    def hand(self, object_id: int, to: int, token: Token) -> None:
        """Tell the home of *object_id* it was handed to process *to*."""

    def call(
        self,
        object_id: int,
        op: str,
        args: tuple[Any, ...],
        timeout: float | None,
        stop: StopLike | None = None,
    ) -> Any:
        """Run *op* on the object homed across the link, and wait for it."""

    async def acall(
        self,
        object_id: int,
        op: str,
        args: tuple[Any, ...],
        timeout: float | None,
        stop: StopLike | None = None,
    ) -> Any:
        """call(), awaited."""

    def post(self, object_id: int, op: str, args: tuple[Any, ...]) -> bool:
        """Run *op* on the object homed across the link, without waiting;
        False, and nothing posted, once the link is closed."""

    def flush(self) -> bool:
        """Wait until the frames posted so far are written; False if the link
        closed first."""

    def start_send(
        self, object_id: int, value: Any, ended: OnEnd
    ) -> Callable[[], None]:
        """Send *value* to the object without waiting, *ended* called once that
        has ended; returns what takes it back."""
        ...

    def watch(self, object_id: int, follower: Waiter) -> Callable[[], None]:
        """Hand *follower* every value of the object; returns what ends that."""
        ...


class _ChanProxy(Chan[T]):
    """A Chan homed in another process: its operations are calls to the home.

    Calls raise ClosedError once the link ends. On an event loop's thread
    ``send()``, ``recv()`` and ``len()`` are refused, timeout=0 too."""

    # __weakref__: the link codec keeps one proxy per object while it lives
    __slots__ = ("_endpoint", "_object_id", "_bounded_at_home", "__weakref__")

    def __init__(self, endpoint: Caller, object_id: int, bounded: bool) -> None:
        """The proxy of the object *object_id* homed across *endpoint*'s link,
        a Chan with a capacity if *bounded*."""
        self._process = True
        self._endpoint = endpoint
        self._object_id = object_id
        self._bounded_at_home = bounded

    def send(
        self, value: T, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> None:
        """As Chan.send(); also raises as pickle.dumps() for *value*.

        Raises:
            OSError: If *value* carries a Chan homed in a third process and main
                could not link its home to the receiver (out of descriptors;
                *errno* says why); sending again may succeed. TimeoutError is
                an OSError too: catch it first.
        """
        _check_may_wait(timeout, "send", "await asend()")
        self._endpoint.call(self._object_id, "send", (value,), timeout, stop)

    def recv(self, timeout: float | None = None, *, stop: StopLike | None = None) -> T:
        """As Chan.recv()."""
        _check_may_wait(timeout, "recv", "await arecv()")
        value = self._endpoint.call(self._object_id, "recv", (), timeout, stop)
        return cast(T, value)

    async def asend(
        self, value: T, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> None:
        """As Chan.asend(); also raises as pickle.dumps() for *value*, and
        OSError as send() does."""
        check_valid(timeout)
        await self._endpoint.acall(self._object_id, "send", (value,), timeout, stop)

    async def arecv(
        self, timeout: float | None = None, *, stop: StopLike | None = None
    ) -> T:
        """As Chan.arecv()."""
        check_valid(timeout)
        value = await self._endpoint.acall(self._object_id, "recv", (), timeout, stop)
        return cast(T, value)

    def _post(self, value: T) -> None:
        """post(), its Chan unbounded: posted to the home, unanswered."""
        if not self._endpoint.post(self._object_id, "send", (value,)):
            raise ClosedError("link closed")

    def flush(self) -> None:
        """As Chan.flush()."""
        if not self._endpoint.flush():
            raise ClosedError("link closed")

    def _bounded(self) -> bool:
        """True if the Chan at the home has a capacity."""
        return self._bounded_at_home

    def _offer(self, value: T) -> None:
        """Post *value* to the home's send, waiting for nothing: sent there at
        once if it has room, else once it does. Dropped once the link is closed;
        _UnsendableError if *value* does not pickle, whatever pickle raised.

        Unlike post(), for a Promise or a Reply: settled once and never waited
        on, an outcome whose home has gone has no one to take it, and they send
        a stand-in for one that does not pickle, which the wrapping keeps apart
        from the Chan's own errors."""
        try:
            self._endpoint.post(self._object_id, "send", (value,))
        except Exception as e:  # post() raises only as it pickles *value*
            raise _UnsendableError(e) from e

    def _start_send(self, value: T, ended: OnEnd) -> Callable[[], None]:
        """As Chan._start_send(); a link that ends meanwhile ends it."""
        return self._endpoint.start_send(self._object_id, value, ended)

    def _undeliverable(self, error: BaseException) -> None:
        """Tell the home: a value relayed to it was lost here."""
        why = RuntimeError(describe(error))  # crosses, whatever *error* is
        self._endpoint.post(self._object_id, "undeliverable", (why,))

    def _feed(self, follower: Waiter) -> Callable[[], None]:
        """As Chan._feed(), also CLOSED as the link ends; ClosedError if it has."""
        return self._endpoint.watch(self._object_id, follower)

    def close(self) -> None:
        """Close the channel at its home; idempotent, and waits for nothing."""
        self._endpoint.post(self._object_id, "close", ())

    def __len__(self) -> int:
        """The values buffered at the home; ClosedError if the link is closed."""
        _check_may_wait(None, "len", "call it from a thread")
        return int(self._endpoint.call(self._object_id, "len", (), None))

    # Iteration and __reduce__ are Chan's own: they use only recv(), arecv()
    # and _process, which the proxy has

    def __repr__(self) -> str:
        """The object it stands for, at its home."""
        return f"<Chan proxy of object {self._object_id}>"


def homed_elsewhere(chan: Chan[Any]) -> bool:
    """True for a Chan homed in another process, held here as its proxy."""
    return isinstance(chan, _ChanProxy)


def _check_may_wait(timeout: float | None, call: str, instead: str) -> None:
    """Refuse a negative *timeout*, and any *call* on an event loop's thread
    or the runtime's I/O thread."""
    check_valid(timeout)
    check_off_io(f"a proxy's {call}()")
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            f"{call}() on a proxy waits for the Chan's home and would block "
            f"the event loop; {instead}"
        )
