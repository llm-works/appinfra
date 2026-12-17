# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""WatchedServer's and Uvicorn's port report, with uvicorn's own startup mocked."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn

from appinfra.app.fastapi.runtime.child import Uvicorn
from appinfra.app.fastapi.runtime.watched_server import WatchedServer
from appinfra.runtime import ChanClosedError, StoppedError


async def _started(server: WatchedServer, sockets: Any = None) -> None:
    """uvicorn's startup, as it ends: started, bound to port 8123."""
    socket = MagicMock()
    socket.getsockname.return_value = ("127.0.0.1", 8123)
    server.servers = [MagicMock(sockets=[socket])]
    server.started = True


@pytest.mark.asyncio
async def test_a_started_server_reports_the_port_it_bound() -> None:
    serving = AsyncMock()
    server = WatchedServer(uvicorn.Config(app=MagicMock()), MagicMock(), serving)

    with patch.object(uvicorn.Server, "startup", new=_started):
        await server.startup()

    serving.assert_awaited_once_with(8123)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [StoppedError("task stopped"), ChanClosedError("link closed")],
    ids=["stop", "parent died"],
)
async def test_a_stop_during_the_port_report_leaves_the_shutdown_to_run(
    error: Exception,
) -> None:
    """The report returns, and the run is announced ready: uvicorn goes on to
    its main loop, whose next tick sees the stop and exits into the normal
    shutdown."""
    ports = MagicMock()
    ports.asend = AsyncMock(side_effect=error)
    service = Uvicorn("uvicorn-test", MagicMock(), MagicMock(), None, ports, 1)
    service.stopping = MagicMock()
    service._announce = MagicMock()

    with patch("appinfra.app.fastapi.runtime.child.this_task") as task:
        task.return_value.id = 7
        await service._serving(8123)

    ports.asend.assert_awaited_once_with(((1, 7), 8123), stop=service.stopping)
    service._announce.assert_called_once()
