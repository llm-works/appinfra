# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""WatchedServer's port report, with uvicorn's own startup mocked."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn

from appinfra.app.fastapi.runtime.watched_server import WatchedServer
from appinfra.runtime import ChanClosedError, StoppedError


async def _started(server: WatchedServer, sockets: Any = None) -> None:
    """uvicorn's startup, as it ends: started, bound to port 8123."""
    socket = MagicMock()
    socket.getsockname.return_value = ("127.0.0.1", 8123)
    server.servers = [MagicMock(sockets=[socket])]
    server.started = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [StoppedError("task stopped"), ChanClosedError("link closed")],
    ids=["stop", "parent died"],
)
async def test_a_stop_during_the_port_report_leaves_the_shutdown_to_run(
    error: Exception,
) -> None:
    """startup() returns: uvicorn goes on to its main loop, whose next tick
    sees the stop and exits into the normal shutdown."""
    events = MagicMock()
    events.asend = AsyncMock(side_effect=error)
    stopping = MagicMock()
    server = WatchedServer(uvicorn.Config(app=MagicMock()), stopping, events)

    with patch.object(uvicorn.Server, "startup", new=_started):
        await server.startup()

    events.asend.assert_awaited_once_with(8123, stop=stopping)
    assert not server.should_exit
