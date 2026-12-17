# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn server that exits once its task is stopping."""

from __future__ import annotations

import socket
from collections.abc import Awaitable, Callable
from typing import Any

import uvicorn

from ....runtime import StopSignal


class WatchedServer(uvicorn.Server):
    """uvicorn Server that stops once its task is stopping.

    uvicorn calls ``on_tick()`` from its main loop every 0.1s. Each tick checks
    the task's stop, which the server's stop sets, and so does the parent's
    death (the task's link ends, including on SIGKILL). Once set, the main
    loop exits into uvicorn's normal shutdown, which drains in-flight
    requests. Those waiting for an IPC reply do not hold it: the stop fails
    their wait with StoppedError; a call still out on a dead parent's link
    fails with ClosedError.

    Once uvicorn has started, *serving* is called with the port it bound:
    with port 0 the OS picks it.
    """

    should_exit: bool  # inherited from uvicorn.Server, declared for mypy
    started: bool  # inherited from uvicorn.Server, declared for mypy
    servers: list[Any]  # inherited from uvicorn.Server, declared for mypy

    def __init__(
        self,
        config: uvicorn.Config,
        stopping: StopSignal,
        serving: Callable[[int], Awaitable[None]],
    ) -> None:
        super().__init__(config)
        self._stopping = stopping
        self._serving = serving

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start uvicorn, then report the port it bound."""
        await super().startup(sockets=sockets)
        if self.started:
            await self._serving(self.servers[0].sockets[0].getsockname()[1])

    async def on_tick(self, counter: int) -> bool:
        """Start shutdown once the task is stopping."""
        if self._stopping.is_set():
            self.should_exit = True
        result: bool = await super().on_tick(counter)
        return result
