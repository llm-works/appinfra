# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Server.start() serving in the caller's process, with a real uvicorn."""

from __future__ import annotations

import asyncio
import errno
import socket
import sys
import threading
from queue import SimpleQueue
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

pytest.importorskip("fastapi")

from appinfra.app.fastapi import CallbackError, ServerBuilder, StartError  # noqa: E402

pytestmark = pytest.mark.usefixtures("uvicorn_loggers")

HOST = "127.0.0.1"
# Seconds the server may take to start or end; reached only on a failure
DUE = 30.0


def _builder(lg: Any, port: int = 0) -> Any:
    return ServerBuilder(lg, "test").with_host(HOST).with_port(port)


async def _failing(_app: Any) -> None:
    raise ValueError("no database")


async def _exiting(_app: Any) -> None:
    """The program exits while the server starts, as from a signal handler: in
    the event loop, not in uvicorn's code."""
    asyncio.get_running_loop().call_soon(sys.exit, 7)
    await asyncio.Event().wait()


async def _exiting_itself(_app: Any) -> None:
    sys.exit(7)


def test_a_failed_bind_raises_start_error() -> None:
    """Not blamed on a shutdown callback, which uvicorn runs before it exits."""
    lg = MagicMock()
    with socket.create_server((HOST, 0)) as taken:
        port = taken.getsockname()[1]

        with pytest.raises(StartError, match=f"{HOST}:{port}: OSError") as raised:
            _builder(lg, port).with_on_shutdown(_failing).build().start()

    assert getattr(raised.value.__cause__, "errno", None) == errno.EADDRINUSE
    assert "server started" not in [c.args[0] for c in lg.info.call_args_list]


def test_a_failed_startup_callback_raises_start_error() -> None:
    """Not blamed on an error the program handles as it calls start()."""
    server = _builder(MagicMock()).with_on_startup(_failing).build()
    try:
        raise OSError("the program's")
    except OSError:
        with pytest.raises(StartError, match="callback '_failing' failed") as raised:
            server.start()

    cause = raised.value.__cause__
    assert isinstance(cause, CallbackError)
    assert isinstance(cause.__cause__, ValueError)


def test_a_missing_certificate_raises_start_error() -> None:
    builder = _builder(MagicMock()).uvicorn.with_ssl("/no/key", "/no/cert").done()

    with pytest.raises(StartError, match="FileNotFoundError"):
        builder.build().start()


@pytest.mark.parametrize("callback", [_exiting, _exiting_itself])
def test_an_exit_of_the_program_during_startup_passes_through(callback: Any) -> None:
    """Also if a shutdown callback fails, for want of what was to start."""
    builder = _builder(MagicMock()).with_on_startup(callback)

    with pytest.raises(SystemExit) as raised:
        builder.with_on_shutdown(_failing).build().start()

    assert raised.value.code == 7


def test_it_tells_the_port_it_serves_on_once_it_listens() -> None:
    connected: SimpleQueue[tuple[int, int]] = SimpleQueue()

    def connect(message: str, extra: dict[str, Any]) -> None:
        if message == "server started":
            with socket.socket() as client:
                port = extra["port"]
                connected.put((port, client.connect_ex((HOST, port))))

    lg = MagicMock()
    lg.info.side_effect = connect
    # It ends after one request: nothing else ends one served on a thread
    server = _builder(lg).uvicorn.with_limit_max_requests(1).done().build()
    serving = threading.Thread(target=server.start, daemon=True)
    serving.start()

    port, refused = connected.get(timeout=DUE)
    try:
        assert not refused
        assert server.port == port
        assert server.is_own_address(HOST, port)
    finally:
        requests.get(f"http://{HOST}:{port}/", timeout=DUE)
        serving.join(DUE)
    assert not serving.is_alive()
    assert server.port == 0  # the configured one: none serves
