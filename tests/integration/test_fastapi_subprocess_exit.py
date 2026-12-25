# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Integration tests for how the uvicorn subprocess exits.

The subprocess must exit when the parent sets the shutdown event (so
Server.stop() returns without escalating to SIGTERM) and when the parent dies
without cleaning up (SIGKILL). In both cases requests waiting on IPC for a
reply must fail at once instead of holding the shutdown for the response
timeout.
"""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing as mp
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from multiprocessing.synchronize import Event as EventType
from pathlib import Path
from typing import Any

import pytest
import requests
from starlette.requests import Request

from appinfra.runtime import StoppedError
from tests.helpers.crash import crash
from tests.helpers.http import wait_ready


def _fastapi_available() -> bool:
    try:
        from appinfra.app.fastapi.runtime.app import FASTAPI_AVAILABLE

        return FASTAPI_AVAILABLE
    except ImportError:
        return False


if not _fastapi_available():
    pytest.skip("FastAPI not available (may be shadowed)", allow_module_level=True)


@dataclass
class _IPCRequest:
    """IPC request that nobody answers."""

    id: str


def _ping_handler() -> dict[str, str]:
    """Readiness route. Module-level for picklability under spawn."""
    return {"status": "ok"}


async def _wait_on_ipc(request: Request) -> dict[str, str]:
    """Wait for an IPC reply that never comes. Module-level for spawn."""
    ipc = request.app.state.ipc_channel
    await ipc.submit(_IPCRequest(id=str(uuid.uuid4())), timeout=60.0)
    return {"status": "answered"}


async def _never_ends(request: Request) -> None:
    """Tell the parent it is open, then hold on, through a stop too."""
    with contextlib.suppress(StoppedError):
        await _wait_on_ipc(request)
    await asyncio.Event().wait()


def _build_server() -> Any:
    """A server on a port the OS picks when its subprocess binds; read it from
    server.port once start_subprocess() returns."""
    from appinfra.app.fastapi.builder.server import ServerBuilder
    from appinfra.log import Logger

    lg = Logger("test-subprocess-exit")
    return (
        ServerBuilder(lg, "test-subprocess-exit")
        .with_host("127.0.0.1")
        .with_port(0)
        .routes.with_route("/ping", _ping_handler, methods=["GET"])
        .with_route("/wait", _wait_on_ipc, methods=["GET"])
        .done()
        .subprocess.with_ipc()
        .done()
        .build()
    )


def _wait_ready(port: int) -> None:
    wait_ready(f"http://127.0.0.1:{port}/ping", deadline_secs=10.0)


def _start_pending_request(
    port: int, reached: Callable[[], bool]
) -> tuple[threading.Thread, dict[str, Any]]:
    """GET /wait in a thread; the result dict gets the outcome and its time.

    *reached* waits for the request on the server's inbox: it is in ipc.submit().
    """
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            resp = requests.get(f"http://127.0.0.1:{port}/wait", timeout=30.0)
            result["outcome"] = resp.status_code
        except requests.exceptions.RequestException as e:
            result["outcome"] = type(e).__name__
        result["done_at"] = time.monotonic()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert reached(), "the request never reached ipc.submit()"
    assert "outcome" not in result, "request finished before shutdown"
    return thread, result


def _pid_gone(pid: int) -> bool:
    """True if the process no longer exists or is a zombie awaiting reaping."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # None: reaped between the kill and the lookup; a zombie whose parent died is
    # reaped by whatever adopted it, at any moment
    return _proc_state(pid) in (None, "Z")


def _proc_state(pid: int) -> str | None:
    """The process's state letter (R, S, Z, ...), or None if it no longer exists.

    /proc on Linux; macOS has none, so BSD ps there. A lookup that fails for any
    other reason raises: reading it as gone let the port check race a server that
    was still shutting down.
    """
    if sys.platform == "darwin":
        ps = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        )
        if ps.returncode != 0 and not ps.stderr.strip():
            return None  # no such process: exit 1 with no output
        ps.check_returncode()
        return ps.stdout.strip()[:1] or None
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


def _port_bindable(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _run_parent(
    started_q: mp.Queue[tuple[int | None, int]], waiting: EventType
) -> None:
    """Start the server subprocess, report its pid and port, set *waiting* once
    a request waits on IPC, then idle."""
    server = _build_server()
    server.start_subprocess()
    started_q.put((server.pid, server.port))
    server.inbox.recv(timeout=60.0)
    waiting.set()
    time.sleep(120)


def _make_shutdown_marker_callback(marker_path_str: str) -> Any:
    """Factory that creates a shutdown callback writing to the given path.

    Lazy resolves this factory in the subprocess with the path as config.
    The path is passed as a string because Path objects may not pickle
    cleanly across all start methods.
    """

    async def _write_marker(app: Any) -> None:
        Path(marker_path_str).write_text("shutdown")

    return _write_marker


def _build_server_with_shutdown_callback(marker_path: Path) -> Any:
    """Build a server, on an OS-picked port, that writes a marker file on shutdown,
    open requests given no time to end."""
    from appinfra.app.fastapi.builder.server import ServerBuilder
    from appinfra.log import Logger
    from appinfra.runtime import Lazy

    lg = Logger("test-shutdown-callback")
    return (
        ServerBuilder(lg, "test-shutdown-callback")
        .with_host("127.0.0.1")
        .with_port(0)
        .routes.with_route("/ping", _ping_handler, methods=["GET"])
        .with_route("/wait", _never_ends, methods=["GET"])
        .done()
        .uvicorn.with_timeout_graceful_shutdown(0)
        .done()
        .with_on_shutdown(
            Lazy(
                "tests.integration.test_fastapi_subprocess_exit:_make_shutdown_marker_callback",
                str(marker_path),
            )
        )
        .subprocess.with_ipc()
        .done()
        .build()
    )


class TestSubprocessExit:
    """The uvicorn subprocess exits promptly when told to or orphaned."""

    def test_stop_does_not_escalate(self) -> None:
        """stop() returns well before its timeout and the child exits cleanly."""
        server = _build_server()
        server.start_subprocess()
        process = server.process
        assert process is not None
        _wait_ready(server.port)

        started = time.monotonic()
        server.stop(timeout=5.0)

        assert time.monotonic() - started < 2.0
        assert process.detail().exitcode == 0

    def test_shutdown_callback_executes_on_stop(self) -> None:
        """Shutdown callbacks registered via the builder run when stop() is called."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "shutdown_marker"
            server = _build_server_with_shutdown_callback(marker)
            server.start_subprocess()
            process = server.process
            assert process is not None
            try:
                _wait_ready(server.port)
                assert not marker.exists(), "marker should not exist before shutdown"

                server.stop(timeout=5.0)
                assert process.detail().exitcode == 0
                assert marker.exists(), "shutdown callback did not write marker"
                assert marker.read_text() == "shutdown"
            finally:
                crash(process)  # nothing to signal once it has ended

    def test_a_request_that_does_not_end_leaves_the_shutdown_its_callbacks(
        self, tmp_path: Path
    ) -> None:
        """It is cancelled once timeout_graceful_shutdown is over."""
        server = _build_server_with_shutdown_callback(tmp_path / "marker")
        server.start_subprocess()
        process = server.process
        assert process is not None
        try:
            _wait_ready(server.port)
            _start_pending_request(
                server.port, lambda: server.inbox.recv(timeout=30.0) is not None
            )
            server.stop(timeout=5.0)
            assert process.detail().exitcode == 0
            assert (tmp_path / "marker").read_text() == "shutdown"
        finally:
            crash(process)  # nothing to signal once it has ended

    def test_stop_fails_request_waiting_on_ipc(self) -> None:
        """A request waiting on IPC fails at once instead of blocking stop()."""
        server = _build_server()
        server.start_subprocess()
        process = server.process
        assert process is not None
        try:
            _wait_ready(server.port)
            thread, result = _start_pending_request(
                server.port,
                # True, or TimeoutError if it never comes
                lambda: server.inbox.recv(timeout=30.0) is not None,
            )

            started = time.monotonic()
            server.stop(timeout=5.0)
            stopped_in = time.monotonic() - started
            thread.join(timeout=5.0)
        finally:
            crash(process)  # nothing to signal once it has ended

        assert stopped_in < 2.0
        assert result["outcome"] == 500
        assert result["done_at"] - started < 2.0

    def test_child_exits_when_parent_is_killed(self) -> None:
        """SIGKILL of the parent frees the port and ends the child within seconds."""
        ctx = mp.get_context("spawn")
        started_q: mp.Queue[tuple[int | None, int]] = ctx.Queue()
        waiting = ctx.Event()
        parent = ctx.Process(target=_run_parent, args=(started_q, waiting))
        parent.start()
        child_pid, port = started_q.get(timeout=30.0)
        assert child_pid is not None
        try:
            _wait_ready(port)
            thread, result = _start_pending_request(port, lambda: waiting.wait(30.0))

            killed_at = time.monotonic()
            os.kill(parent.pid, signal.SIGKILL)
            parent.join(timeout=5.0)
            # Keep the first observation: an exiting process passes through
            # short states (zombie, reaped) that a second look can misread
            deadline = killed_at + 10.0
            gone = _pid_gone(child_pid)
            while not gone and time.monotonic() < deadline:
                time.sleep(0.05)
                gone = _pid_gone(child_pid)
            exited_in = time.monotonic() - killed_at
            thread.join(timeout=5.0)

            assert gone, "child outlived its parent"
            assert exited_in < 8.0
            assert result["done_at"] - killed_at < 8.0
            assert _port_bindable(port)
        finally:
            if not _pid_gone(child_pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)
