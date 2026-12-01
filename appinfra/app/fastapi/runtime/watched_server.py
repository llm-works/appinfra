# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn server that exits once its service is stopping."""

from __future__ import annotations

import socket
from ctypes import c_int
from typing import Any

import uvicorn

from ....runtime import StopToken


class WatchedServer(uvicorn.Server):
    """uvicorn Server that stops once its service is stopping.

    uvicorn calls ``on_tick()`` from its main loop every 0.1s. Each tick checks
    the service's stopping token: the run's task token, which the service's
    stop sets, and so does the parent's death (the run's link ends, including
    on SIGKILL). Once set, the main loop exits into uvicorn's normal shutdown,
    which drains in-flight requests. Those waiting for an IPC reply do not
    hold it: the token's stop fails their wait with StoppedError; a call still
    out on a dead parent's link fails with ClosedError.

    Once uvicorn has started, the port it bound goes to ``bound_port``, shared with
    the parent, and only then is ``ready`` set: with port 0 the OS picks the port, and
    the parent reads it as soon as the server counts as up.
    """

    should_exit: bool  # inherited from uvicorn.Server, declared for mypy
    started: bool  # inherited from uvicorn.Server, declared for mypy
    servers: list[Any]  # inherited from uvicorn.Server, declared for mypy

    def __init__(
        self,
        config: uvicorn.Config,
        stopping: StopToken,
        bound_port: c_int,
    ) -> None:
        super().__init__(config)
        self._stopping = stopping
        self._bound_port = bound_port
        self.ready = False

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start uvicorn, then publish the port it bound and mark the server ready."""
        await super().startup(sockets=sockets)
        if self.started:
            self._bound_port.value = self.servers[0].sockets[0].getsockname()[1]
            self.ready = True

    async def on_tick(self, counter: int) -> bool:
        """Start shutdown once the service is stopping."""
        if self._stopping.is_set():
            self.should_exit = True
        result: bool = await super().on_tick(counter)
        return result
