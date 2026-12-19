# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn server that exits once its task is stopping."""

from __future__ import annotations

import socket
from collections.abc import Awaitable, Callable
from typing import Any

import uvicorn

from ....net.address import ip_of
from ....runtime import StopSignal
from .ipc import Bound


class WatchedServer(uvicorn.Server):
    """A uvicorn Server that shuts down once *stopping* is set, checked each tick;
    *serving* is awaited with the addresses it bound once it has started."""

    should_exit: bool  # inherited from uvicorn.Server, declared for mypy
    started: bool  # inherited from uvicorn.Server, declared for mypy
    servers: list[Any]  # inherited from uvicorn.Server, declared for mypy

    def __init__(
        self,
        config: uvicorn.Config,
        stopping: StopSignal,
        serving: Callable[[Bound], Awaitable[None]],
    ) -> None:
        super().__init__(config)
        self._stopping = stopping
        self._serving = serving

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start uvicorn, then report the address and port of each socket."""
        await super().startup(sockets=sockets)
        if self.started:
            names = (s.getsockname() for srv in self.servers for s in srv.sockets)
            await self._serving(tuple((ip_of(n), int(n[1])) for n in names))

    async def on_tick(self, counter: int) -> bool:
        """Start shutdown once the task is stopping."""
        if self._stopping.is_set():
            self.should_exit = True
        result: bool = await super().on_tick(counter)
        return result
