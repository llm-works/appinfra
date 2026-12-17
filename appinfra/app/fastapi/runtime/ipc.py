# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The FastAPI subprocess's side of its IPC: requests to the parent, which
server.inbox takes, each with where its reply goes."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from ....runtime import Chan, ChanReply
from ....runtime.chan import ClosedError
from ....runtime.core.task import _current_stop
from ..config.ipc import IPCConfig

# A run of a server's subprocess: the server's start, the run's task id. Later
# runs compare greater: a start's runs share a runtime, whose ids grow
Run = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Request:
    """A route's request: a ChanReply for submit()'s one reply or a Chan for
    stream()'s values, and its *id* within the subprocess's *run*."""

    body: Any
    reply: ChanReply[Any] | Chan[Any]
    run: Run
    id: int


@dataclass(frozen=True, slots=True)
class GaveUp:
    """The route of submit() *id* of *run* stopped waiting for its reply."""

    run: Run
    id: int


@dataclass(frozen=True, slots=True)
class Failure:
    """A stream value that fails its stream: stream() raises *error*."""

    error: Exception


@dataclass(frozen=True, slots=True)
class Final:
    """A stream's last value: a stream closed without one, or a Failure, ended
    before it was done."""

    value: Any


def requests_chan(config: IPCConfig) -> Chan[Any]:
    """A server's requests Chan: room for as many requests as the subprocess
    lets be in flight, a GaveUp for each, and the inbox's one wake."""
    return Chan(2 * config.max_pending + 1)


class IPCChannel:
    """Request/reply from the FastAPI subprocess's routes to the parent.

    Example:
        async def work(data: str, request: Request):
            return await request.app.state.ipc_channel.submit(data, timeout=60.0)
    """

    def __init__(self, requests: Chan[Any], config: IPCConfig, run: Run) -> None:
        self._requests = requests
        self._config = config
        self._run = run  # the subprocess's run, its requests are stamped with
        self._ids = itertools.count(1)
        self._pending_count = 0

    @property
    def pending_count(self) -> int:
        """Requests awaiting their reply."""
        return self._pending_count

    @property
    def health_status(self) -> dict[str, Any]:
        """pending_requests, max_pending, and is_healthy: under max_pending."""
        return {
            "pending_requests": self._pending_count,
            "max_pending": self._config.max_pending,
            "is_healthy": self._pending_count < self._config.max_pending,
        }

    async def submit(self, request: Any, timeout: float | None = None) -> Any:
        """Send *request* to the parent and return its reply; *timeout*
        (default: the configured response timeout) bounds the whole exchange.

        Raises:
            RuntimeError: If max_pending requests are in flight already.
            TimeoutError: If no reply came in time.
            ClosedError: If the parent closed its requests.
            Exception: What the parent failed the request with.
        """
        self._admit()
        ident = next(self._ids)
        try:
            # The stop of the task the server runs in ends the exchange
            return await self._requests.acall(
                lambda reply: Request(request, reply, self._run, ident),
                self._timeout(timeout),
                stop=_current_stop(),
            )
        except (TimeoutError, asyncio.CancelledError):
            await self._give_up(ident)
            raise
        finally:
            self._pending_count -= 1

    async def stream(
        self, request: Any, timeout: float | None = None
    ) -> AsyncIterator[Any]:
        """Send *request* to the parent and yield the values it replies with,
        up to its final one; *timeout* bounds the send and each value. Close
        it as the response ends: IPCStreamingResponse does.

        Raises:
            RuntimeError: If max_pending requests are in flight already.
            TimeoutError: If a value did not come in time.
            ClosedError: If the parent closed its requests, or ended the
                stream before its final value.
            Exception: What the parent failed the request with.
        """
        reply: Chan[Any] = Chan(self._config.reply_capacity)
        self._admit()
        try:
            wait = self._timeout(timeout)
            stop = _current_stop()
            sent = Request(request, reply, self._run, next(self._ids))
            await self._requests.asend(sent, timeout=wait, stop=stop)
            while True:
                try:
                    value = await reply.arecv(timeout=wait, stop=stop)
                except ClosedError:
                    raise ClosedError("stream ended before its final value") from None
                if isinstance(value, Failure):
                    raise value.error
                if isinstance(value, Final):
                    yield value.value
                    return
                yield value
        finally:
            reply.close()  # the parent's next send to it raises ClosedError
            self._pending_count -= 1

    def _admit(self) -> None:
        """Count one more request in flight, or refuse it over max_pending."""
        if self._pending_count >= self._config.max_pending:
            raise RuntimeError(
                f"Max pending requests exceeded ({self._config.max_pending})"
            )
        self._pending_count += 1

    async def _give_up(self, ident: int) -> None:
        """Tell the parent submit() *ident* waits no more; dropped if the
        requests Chan is full or closed."""
        with contextlib.suppress(ClosedError, TimeoutError):
            await self._requests.asend(GaveUp(self._run, ident), timeout=0)

    def _timeout(self, timeout: float | None) -> float:
        return self._config.response_timeout if timeout is None else timeout
