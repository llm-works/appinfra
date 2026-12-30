# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The example process_server.py: its route, and the coroutine that answers what
the route sends."""

from __future__ import annotations

import importlib
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import requests

from appinfra.app.fastapi import Server, ServerBuilder
from appinfra.log import Logger
from appinfra.runtime import Runtime
from tests.helpers.crash import crash
from tests.helpers.http import wait_ready
from tests.helpers.server import pids_of


def _fastapi_available() -> bool:
    try:
        from appinfra.app.fastapi.runtime.app import FASTAPI_AVAILABLE

        return FASTAPI_AVAILABLE
    except ImportError:
        return False


if not _fastapi_available():
    pytest.skip("FastAPI not available (may be shadowed)", allow_module_level=True)

EXAMPLE = Path(__file__).resolve().parents[2] / "appinfra/examples/07_fastapi"

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def example(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """The example as a module its server's children import by name: they
    start with this process's sys.path."""
    monkeypatch.syspath_prepend(str(EXAMPLE))
    yield importlib.import_module("process_server")


def _until(condition: Callable[[], bool]) -> bool:
    """Whether *condition* holds before DUE, for a change nothing signals
    here: a restarted child. The deadline is the failure path."""
    deadline = time.monotonic() + DUE
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _server(rt: Runtime, shout: Callable[..., Any]) -> Server:
    """The example's server, on a port of its own and restarted at once."""
    return (
        ServerBuilder(Logger("test"), "api")
        .with_port(0)
        .with_restart_delay(0.0)
        .subprocess.with_ipc()
        .with_runtime(rt)
        .done()
        .routes.with_route("/shout/{text}", shout)
        .done()
        .build()
    )


def test_the_example_answers_across_a_restart(example: ModuleType) -> None:
    """Auto-restart is on: a crashed server comes back, and its routes are
    answered as before."""
    with Runtime(Logger("test")) as rt:
        server = _server(rt, example.shout)
        rt.spawn(example.answer, server.inbox)
        server.start_subprocess()
        try:
            url = f"http://127.0.0.1:{server.port}"
            answer = requests.get(f"{url}/shout/hi", timeout=DUE).json()
            assert answer == {"answer": "HI"}

            crashed = pids_of(server)
            crash(server.processes[0])
            # The new run's port reads 0 until it has bound
            assert _until(lambda: pids_of(server) - crashed and server.port)
            url = f"http://127.0.0.1:{server.port}"
            wait_ready(f"{url}/shout/again", deadline_secs=DUE)
            answer = requests.get(f"{url}/shout/again", timeout=DUE).json()
            assert answer == {"answer": "AGAIN"}
        finally:
            server.stop(timeout=5.0)
