# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn server that exits once its task is stopping."""

from __future__ import annotations

import contextlib
import socket
from typing import Any

import uvicorn

from ....runtime import Chan, ChanClosedError, StoppedError, StopSignal


class WatchedServer(uvicorn.Server):
    """uvicorn Server that stops once its task is stopping.

    uvicorn calls ``on_tick()`` from its main loop every 0.1s. Each tick checks
    the task's stop, which the server's stop sets, and so does the parent's
    death (the task's link ends, including on SIGKILL). Once set, the main
    loop exits into uvicorn's normal shutdown, which drains in-flight
    requests. Those waiting for an IPC reply do not hold it: the stop fails
    their wait with StoppedError; a call still out on a dead parent's link
    fails with ClosedError.

    Once uvicorn has started, the port it bound is sent on *events*: with
    port 0 the OS picks it, and the parent counts the server up on it.
    """

    should_exit: bool  # inherited from uvicorn.Server, declared for mypy
    started: bool  # inherited from uvicorn.Server, declared for mypy
    servers: list[Any]  # inherited from uvicorn.Server, declared for mypy

    def __init__(
        self, config: uvicorn.Config, stopping: StopSignal, events: Chan[Any]
    ) -> None:
        super().__init__(config)
        self._stopping = stopping
        self._events = events

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start uvicorn, then send the port it bound."""
        await super().startup(sockets=sockets)
        if self.started:
            port: int = self.servers[0].sockets[0].getsockname()[1]
            # A stop now, or the parent's death, is seen again by on_tick,
            # which exits into the normal shutdown; raised, it would skip it
            with contextlib.suppress(StoppedError, ChanClosedError):
                await self._events.asend(port, stop=self._stopping)

    async def on_tick(self, counter: int) -> bool:
        """Start shutdown once the task is stopping."""
        if self._stopping.is_set():
            self.should_exit = True
        result: bool = await super().on_tick(counter)
        return result
