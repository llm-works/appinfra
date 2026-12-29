# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""WatchedServer's and ServerRun's port report, with uvicorn's own startup mocked."""

from __future__ import annotations

import asyncio
import logging
import math
import pickle
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn

from appinfra.app.fastapi.config.api import ApiConfig
from appinfra.app.fastapi.errors import StartError, StartTimeoutError
from appinfra.app.fastapi.runtime.child import ServerRun
from appinfra.app.fastapi.runtime.watched_server import (
    BoundServer,
    WatchedServer,
    _stopped_log,
)
from appinfra.runtime import ChanClosedError, StoppedError, StopSignal

pytestmark = pytest.mark.usefixtures("uvicorn_loggers")


def _config() -> uvicorn.Config:
    """A config with its app loaded, as uvicorn has it before its startup."""
    config = uvicorn.Config(app=MagicMock())
    config.loaded_app = config.app
    return config


def _socket(*name: Any) -> MagicMock:
    """A bound socket whose getsockname() gives *name*."""
    sock = MagicMock()
    sock.getsockname.return_value = name
    return sock


async def _started(server: WatchedServer, sockets: Any = None) -> None:
    """uvicorn's startup, as it ends: started, bound to port 8123."""
    server.servers = [MagicMock(sockets=[_socket("127.0.0.1", 8123)])]
    server.started = True


async def _started_on_two(server: WatchedServer, sockets: Any = None) -> None:
    """A host resolving to both loopbacks on port 0: a port of its own each."""
    v4, v6 = _socket("127.0.0.1", 34685), _socket("::1", 42935, 0, 0)
    server.servers = [MagicMock(sockets=[v4, v6])]
    server.started = True


DUE = math.inf  # a start deadline these tests never reach


async def _never_started(server: WatchedServer, sockets: Any = None) -> None:
    """uvicorn's startup stuck: an app's lifespan startup that never returns."""
    await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("started", "error", "raised"),
    [
        (False, SystemExit(7), SystemExit),
        (False, OSError("no certificate"), StartError),
        (False, StartTimeoutError("not in time"), StartTimeoutError),
        (True, SystemExit(0), SystemExit),
        (True, OSError("while serving"), OSError),
    ],
)
async def test_only_an_error_before_it_serves_is_a_start_error(
    started: bool, error: BaseException, raised: type[BaseException]
) -> None:
    server = BoundServer(_config(), AsyncMock())
    server.started = started

    with (
        patch.object(uvicorn.Server, "serve", AsyncMock(side_effect=error)),
        pytest.raises(raised) as caught,
    ):
        await server.serve()

    assert type(caught.value) is raised


async def _exiting(server: BoundServer, sockets: Any = None) -> None:
    raise SystemExit(7)


async def _exiting_on_an_error(server: BoundServer, sockets: Any = None) -> None:
    try:
        raise OSError("in a signal handler")
    except OSError:
        raise SystemExit(7)


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [_exiting, _exiting_on_an_error])
async def test_the_programs_exit_in_uvicorns_startup_passes_through(
    startup: Any,
) -> None:
    """From a signal handler, say; not taken for a failed bind because of an
    error the program handles meanwhile."""
    server = BoundServer(_config(), AsyncMock())
    server.lifespan = MagicMock(startup_failed=False, shutdown_event=asyncio.Event())

    with (
        patch.object(uvicorn.Server, "startup", new=startup),
        pytest.raises(SystemExit) as raised,
    ):
        try:
            raise OSError("the program's")
        except OSError:
            await server.startup()

    assert raised.value.code == 7


@pytest.mark.asyncio
async def test_a_startup_that_returns_unstarted_is_a_start_error() -> None:
    """As older versions of uvicorn do when a startup callback fails."""
    serving = AsyncMock()
    server = BoundServer(_config(), serving)

    with (
        patch.object(uvicorn.Server, "startup", AsyncMock()),
        pytest.raises(StartError),
    ):
        await server.startup()

    serving.assert_not_awaited()


@pytest.mark.parametrize(
    ("last", "logged"),
    [
        ("asyncio.exceptions.CancelledError", False),
        ("RuntimeError: cleanup failed after CancelledError", True),
    ],
)
def test_a_stopped_startup_logs_errors_not_its_cancellation(
    last: str, logged: bool
) -> None:
    report = f"Traceback (most recent call last):\n  ...\n{last}\n"

    assert bool(_stopped_log.filter(logging.makeLogRecord({"msg": report}))) is logged


@pytest.mark.asyncio
async def test_a_stopped_startups_logger_is_turned_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The program's own dictConfig() turns off the loggers it finds."""
    monkeypatch.setattr(_stopped_log, "disabled", True)
    stopping = MagicMock(stopped=AsyncMock())  # set already
    server = WatchedServer(_config(), stopping, AsyncMock(), DUE)
    server.lifespan = MagicMock()

    with patch.object(uvicorn.Server, "startup", new=_never_started):
        await server.startup()

    assert server.lifespan.logger is _stopped_log
    assert not _stopped_log.disabled


@pytest.mark.asyncio
async def test_a_startup_not_done_within_the_start_timeout_fails() -> None:
    """The run fails, a failure its restart policy counts."""
    serving = AsyncMock()
    server = WatchedServer(_config(), StopSignal(), serving, time.monotonic())

    with (
        patch.object(uvicorn.Server, "startup", new=_never_started),
        pytest.raises(StartTimeoutError, match=r"uvicorn not serving"),
    ):
        await server.startup()

    serving.assert_not_awaited()


def test_a_start_timeout_crosses_to_the_parent_as_itself() -> None:
    """Raised in the child, it reaches the parent as the run's cause."""
    error = pickle.loads(pickle.dumps(StartTimeoutError("uvicorn not serving")))
    assert type(error) is StartTimeoutError
    assert str(error) == "uvicorn not serving"


@pytest.mark.asyncio
async def test_a_started_server_reports_the_address_it_bound() -> None:
    serving = AsyncMock()
    server = WatchedServer(_config(), MagicMock(), serving, DUE)

    with patch.object(uvicorn.Server, "startup", new=_started):
        await server.startup()

    serving.assert_awaited_once_with((("127.0.0.1", 8123),))


@pytest.mark.asyncio
async def test_a_startup_before_a_finite_deadline_serves() -> None:
    """A deadline still ahead leaves the startup its time: not taken as passed."""
    serving = AsyncMock()
    deadline = time.monotonic() + 60.0
    server = WatchedServer(_config(), MagicMock(), serving, deadline)

    with patch.object(uvicorn.Server, "startup", new=_started):
        await server.startup()

    serving.assert_awaited_once_with((("127.0.0.1", 8123),))


@pytest.mark.asyncio
async def test_each_socket_is_reported_with_its_own_port() -> None:
    serving = AsyncMock()
    server = WatchedServer(_config(), MagicMock(), serving, DUE)

    with patch.object(uvicorn.Server, "startup", new=_started_on_two):
        await server.startup()

    serving.assert_awaited_once_with((("127.0.0.1", 34685), ("::1", 42935)))


async def _started_link_local(server: WatchedServer, sockets: Any = None) -> None:
    """Bound to a link-local address: its scope, the interface, comes apart."""
    server.servers = [MagicMock(sockets=[_socket("fe80::1234", 8123, 0, 2)])]
    server.started = True


@pytest.mark.asyncio
async def test_a_link_local_address_is_reported_with_its_scope() -> None:
    serving = AsyncMock()
    server = WatchedServer(_config(), MagicMock(), serving, DUE)

    with patch.object(uvicorn.Server, "startup", new=_started_link_local):
        await server.startup()

    serving.assert_awaited_once_with((("fe80::1234%2", 8123),))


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
    service = ServerRun("uvicorn-test", [], ApiConfig(), MagicMock(), ports, 1)
    service.stopping = MagicMock()
    service._announce = MagicMock()

    with patch("appinfra.app.fastapi.runtime.child.this_task") as task:
        task.return_value.id = 7
        await service._serving((("127.0.0.1", 8123),))

    ports.asend.assert_awaited_once_with(
        ((1, 7), (("127.0.0.1", 8123),)), stop=service.stopping
    )
    service._announce.assert_called_once()
