# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn as a server that serves or raises, and one that also exits once its
task is stopping."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

import uvicorn

from ....net.address import ip_of
from ....runtime import StopSignal
from ..errors import StartError, StartTimeoutError
from .child import Bound

# For the lifespan of a stopped startup: its errors, but not that it was cancelled
_stopped_log = logging.getLogger("uvicorn.error.stopped")
_CANCELLED = "\nasyncio.exceptions.CancelledError\n"  # a traceback's last line
_stopped_log.addFilter(lambda r: not r.getMessage().endswith(_CANCELLED))


def _noting(app: Any, errors: list[BaseException]) -> Any:
    """*app*, what it raises added to *errors*."""

    async def noting(*args: Any) -> None:
        try:
            await app(*args)
        except BaseException as e:
            errors.append(e)
            raise

    return noting


class BoundServer(uvicorn.Server):
    """A uvicorn Server that serves or raises StartError; *serving* is awaited
    with the addresses it bound once it has started."""

    should_exit: bool  # inherited from uvicorn.Server, declared for mypy
    started: bool  # inherited from uvicorn.Server, declared for mypy
    servers: list[Any]  # inherited from uvicorn.Server, declared for mypy

    def __init__(
        self, config: uvicorn.Config, serving: Callable[[Bound], Awaitable[None]]
    ) -> None:
        super().__init__(config)
        self._serving = serving

    def run(self, sockets: list[socket.socket] | None = None) -> None:
        """Serve until told to exit, by an interrupt too."""
        # uvicorn shuts down on SIGINT, then raises it again
        with contextlib.suppress(KeyboardInterrupt):
            super().run(sockets=sockets)

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        """Serve until told to exit; StartError for an error before it serves."""
        try:
            await super().serve(sockets=sockets)
        except StartError:
            raise
        except Exception as e:
            if self.started:
                raise
            raise self._not_started(repr(e)) from e

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start uvicorn, then report the address and port of each socket."""
        await self._start(sockets)
        if self.started:  # not if told to exit meanwhile
            names = (s.getsockname() for srv in self.servers for s in srv.sockets)
            await self._serving(tuple((ip_of(n), int(n[1])) for n in names))

    async def _start(self, sockets: list[socket.socket] | None) -> None:
        """Run uvicorn's own startup."""
        handled = sys.exception()  # by the program, as it calls start()
        app = self.config.loaded_app
        errors: list[BaseException] = []  # the app's: uvicorn only logs them
        self.config.loaded_app = _noting(app, errors)
        try:
            await super().startup(sockets=sockets)
        except SystemExit as e:
            if not self.lifespan.startup_failed:
                cause = e.__context__  # uvicorn exits in handling the bind's error
                if cause is handled or not isinstance(cause, OSError):
                    raise  # the program's own exit, from a signal handler say
                raise self._not_started(repr(cause)) from cause
        finally:
            self.config.loaded_app = app
        if not self.started:  # older versions return when the app's startup fails
            error = errors[0] if errors else None
            if isinstance(error, SystemExit):
                raise error
            raise self._not_started(f"the app's startup failed: {error!r}") from error

    def _not_started(self, why: str) -> StartError:
        """The error for a server that did not start."""
        at = f"{self.config.host}:{self.config.port}"
        return StartError(f"uvicorn did not start on {at}: {why}")


class WatchedServer(BoundServer):
    """A BoundServer that shuts down once *stopping* is set, checked each tick,
    and is to start by *deadline* (time.monotonic()), else StartTimeoutError."""

    def __init__(
        self,
        config: uvicorn.Config,
        stopping: StopSignal,
        serving: Callable[[Bound], Awaitable[None]],
        deadline: float,
    ) -> None:
        super().__init__(config, serving)
        self._stopping = stopping
        self._deadline = deadline

    async def _start(self, sockets: list[socket.socket] | None) -> None:
        """Run uvicorn's own startup, until the deadline or a stop."""
        # Before the main loop: a stop's tick cannot end a startup stuck here
        left = max(0.0, self._deadline - time.monotonic())
        try:
            async with asyncio.timeout(left) as limit:
                watch = asyncio.create_task(self._end_at_stop(limit))
                try:
                    await super()._start(sockets)
                finally:
                    watch.cancel()
        except TimeoutError:
            if self._stopping.is_set():
                self.should_exit = True
                _stopped_log.disabled = False  # by a program's dictConfig(), say
                self.lifespan.logger = _stopped_log
                return
            raise StartTimeoutError(
                "uvicorn not serving by its start deadline"
            ) from None

    async def _end_at_stop(self, limit: asyncio.Timeout) -> None:
        """Have *limit*, the startup's, expire once the task is stopping."""
        await self._stopping.stopped()
        limit.reschedule(0)

    async def on_tick(self, counter: int) -> bool:
        """Start shutdown once the task is stopping."""
        if self._stopping.is_set():
            self.should_exit = True
        result: bool = await super().on_tick(counter)
        return result
