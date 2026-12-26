# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn server that exits once its task is stopping."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any

import uvicorn

from ....net.address import ip_of
from ....runtime import StopSignal
from ..errors import StartTimeoutError
from .child import Bound

# For the lifespan of a stopped startup: its errors, but not that it was cancelled
_stopped_log = logging.getLogger("uvicorn.error.stopped")
_CANCELLED = "\nasyncio.exceptions.CancelledError\n"  # a traceback's last line
_stopped_log.addFilter(lambda r: not r.getMessage().endswith(_CANCELLED))


class WatchedServer(uvicorn.Server):
    """A uvicorn Server that shuts down once *stopping* is set, checked each tick;
    *serving* is awaited with the addresses it bound once it has started, which
    is to be by *deadline* (time.monotonic()), else StartTimeoutError."""

    should_exit: bool  # inherited from uvicorn.Server, declared for mypy
    started: bool  # inherited from uvicorn.Server, declared for mypy
    servers: list[Any]  # inherited from uvicorn.Server, declared for mypy

    def __init__(
        self,
        config: uvicorn.Config,
        stopping: StopSignal,
        serving: Callable[[Bound], Awaitable[None]],
        deadline: float,
    ) -> None:
        super().__init__(config)
        self._stopping = stopping
        self._serving = serving
        self._deadline = deadline

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start uvicorn, then report the address and port of each socket."""
        # Before the main loop: a stop's tick cannot end a startup stuck here
        left = max(0.0, self._deadline - time.monotonic())
        try:
            async with asyncio.timeout(left) as limit:
                watch = asyncio.create_task(self._end_at_stop(limit))
                try:
                    await super().startup(sockets=sockets)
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
        if self.started:
            names = (s.getsockname() for srv in self.servers for s in srv.sockets)
            await self._serving(tuple((ip_of(n), int(n[1])) for n in names))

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
