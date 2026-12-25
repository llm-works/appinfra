# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A subprocess-mode server as a process task of a Runtime, started again
after a crash: what its supervision means, through the server's public API.
The server is given the test's runtime (with_runtime())."""

from __future__ import annotations

import asyncio
import functools
import os
import signal
import socket
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import Runtime, this_task
from tests.helpers.crash import crash
from tests.helpers.http import wait_ready
from tests.helpers.wait import wait_until


def _fastapi_available() -> bool:
    try:
        from appinfra.app.fastapi.runtime.app import FASTAPI_AVAILABLE

        return FASTAPI_AVAILABLE
    except ImportError:
        return False


if not _fastapi_available():
    pytest.skip("FastAPI not available (may be shadowed)", allow_module_level=True)

from appinfra.app.fastapi.errors import StartError  # noqa: E402  # after the skip
from tests.helpers.runtime import local_config

NAME = "test-server-runtime"
# Seconds a child process may take to start or end; reached only on a failure
DUE = 30.0


def _ping_handler() -> dict[str, str]:
    """Readiness route. Module-level for picklability under spawn."""
    return {"status": "ok"}


async def _startup_until_stopped(_app: Any) -> None:
    """A startup callback held until the child's task is told to stop: uvicorn
    binds after it, so the child serves no port before the stop."""
    await this_task().stop.stopped()


async def _signal_then_hold(port: int, _app: Any) -> None:
    """A startup callback that connects to *port* once it runs, then is held
    until the child's task is told to stop."""
    with socket.create_connection(("127.0.0.1", port), timeout=DUE):
        pass
    await this_task().stop.stopped()


async def _never_shuts_down(_app: Any) -> None:
    """A shutdown callback that never returns: the child ignores its stop."""
    await asyncio.Event().wait()


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(Logger(NAME), local_config())
    runtime.start()
    yield runtime
    runtime.cancel(10.0).join()


def _build_server(rt: Runtime, port: int = 0, **subprocess: Any) -> Any:
    """A subprocess-mode server in *rt*; *subprocess* are with_*() settings of
    the subprocess facet, by name: auto_restart=False calls with_auto_restart(False)."""
    from appinfra.app.fastapi.builder.server import ServerBuilder

    builder = (
        ServerBuilder(Logger(NAME), NAME)
        .with_host("127.0.0.1")
        .with_port(port)
        .routes.with_route("/ping", _ping_handler, methods=["GET"])
        .done()
    )
    facet = builder.subprocess.with_ipc().with_runtime(rt)
    for setting, value in subprocess.items():
        getattr(facet, f"with_{setting}")(value)
    return facet.done()


def _wait_ready(server: Any) -> None:
    wait_ready(f"http://127.0.0.1:{server.port}/ping", deadline_secs=10.0)


def _crash_and_wait(server: Any) -> None:
    """Kill the server's child; return once the server sees its run ended."""
    process = server.process
    assert process is not None
    crash(process)
    assert wait_until(lambda: server.process is None, DUE), "the crash went unseen"


class TestSupervision:
    def test_a_crashed_server_is_restarted(self, rt: Runtime) -> None:
        """Killed, the server's child is replaced by a new one that serves."""
        server = _build_server(rt, restart_delay=0.1).build()
        server.start_subprocess()
        try:
            first = server.pid
            process = server.process
            assert process is not None

            crash(process)

            assert wait_until(
                lambda: server.pid not in (None, first) and server.port != 0, DUE
            )
            _wait_ready(server)
        finally:
            server.stop(timeout=5.0)

    def test_a_crashed_servers_port_reads_unbound_until_it_restarts(
        self, rt: Runtime
    ) -> None:
        """Killed, its child binds no port: the server reads none while it
        waits to restart it."""
        server = _build_server(rt, restart_delay=30.0).build()
        server.start_subprocess()
        try:
            assert server.port != 0
            _crash_and_wait(server)
            assert server.port == 0, "the dead child's port is not the server's"
        finally:
            server.stop(timeout=5.0)

    def test_a_start_in_a_restart_delay_is_refused(self, rt: Runtime) -> None:
        """Crashed and waiting to restart, the server is still supervised:
        another start is refused, and works again once stopped."""
        server = _build_server(rt, restart_delay=60.0).build()
        server.start_subprocess()
        try:
            first = server.pid
            _crash_and_wait(server)

            with pytest.raises(RuntimeError, match="already running"):
                server.start_subprocess()

            server.stop(timeout=5.0)  # ends the delay
            server.start_subprocess()
            assert server.pid not in (None, first)
        finally:
            server.stop(timeout=5.0)

    def test_an_interrupted_server_ends_without_a_restart(self, rt: Runtime) -> None:
        """Ctrl-C reaching the child alone ends its server cleanly, and it is
        not started again: the server takes a new start."""
        server = _build_server(rt).build()
        server.start_subprocess()
        try:
            process = server.process
            assert process is not None and server.pid is not None

            os.kill(server.pid, signal.SIGINT)

            assert wait_until(lambda: server.process is None, DUE)
            assert process.detail().exitcode == 0
            # Private: the follower, which ends just after the run's end is seen
            follower = server._follower
            assert wait_until(
                lambda: follower is not None and not follower.alive(), DUE
            )
            server.start_subprocess()  # taken: no run follows a clean end
        finally:
            server.stop(timeout=5.0)


class TestStop:
    def test_a_hung_server_is_killed(self, rt: Runtime) -> None:
        """A child that does not end within stop()'s timeout is killed, and
        stop() returns once it has ended."""
        server = (
            _build_server(rt).with_on_shutdown(_never_shuts_down, name="hang").build()
        )
        server.start_subprocess()
        process = server.process
        assert process is not None
        _wait_ready(server)

        server.stop(timeout=0.2)

        detail = process.detail()
        assert not detail.alive
        assert detail.exitcode == -signal.SIGKILL

    def test_a_stop_gives_its_own_timeout_not_the_runtimes(self) -> None:
        """The runtime's stop_timeout would kill the child at once."""
        rt = Runtime(Logger(NAME), local_config(stop_timeout=0.001))
        rt.start()
        try:
            server = _build_server(rt).build()
            server.start_subprocess()
            process = server.process
            assert process is not None

            server.stop(timeout=DUE)

            assert process.detail().exitcode == 0
        finally:
            rt.cancel(10.0).join()

    def test_a_blocking_start_returns_when_stopped_in_a_restart_delay(
        self, rt: Runtime
    ) -> None:
        """start() blocks until the server will not run again: killed, its
        child waits out the restart delay, and a stop() then ends the wait."""
        server = _build_server(rt, restart_delay=30.0).build()
        starter = threading.Thread(target=server.start, daemon=True)
        starter.start()
        assert wait_until(lambda: server.process is not None and server.port != 0, DUE)
        # Its port is reported before it is ready: a crash then fails the start
        assert wait_until(lambda: server._follower is not None, DUE)  # Private
        _crash_and_wait(server)
        server.stop(timeout=5.0)

        starter.join(30.0)  # the timeout is the failure path
        assert not starter.is_alive(), "start() still blocks"

    def test_a_stop_of_the_task_in_the_blocking_start_stops_the_server(
        self, rt: Runtime
    ) -> None:
        server = _build_server(rt).build()
        starter = rt.spawn(server.start)
        assert wait_until(lambda: server.port != 0, DUE)

        assert starter.cancel().join(DUE), "start() still blocks"
        assert not server.is_running
        assert server.process is None

    def test_a_stop_as_the_blocking_start_hands_off_ends_it_cleanly(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stop() lands right after start_subprocess() returns, before start()
        waits on the server's supervision: start() returns, as after any
        stop()."""
        server = _build_server(rt).build()
        start_subprocess = server.start_subprocess

        def then_stopped() -> None:
            start_subprocess()
            server.stop(timeout=5.0)  # as another thread's, at the handoff

        monkeypatch.setattr(server, "start_subprocess", then_stopped)
        server.start()  # returns: the timeout of the suite is the failure path

        assert not server.is_running
        assert server.process is None

    def test_a_stop_during_start_leaves_no_child(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stop() from another thread while start_subprocess() waits for the
        server: the start fails and no child is left running. The child's
        startup is held until the stop, so it cannot serve first."""
        server = (
            _build_server(rt)
            .with_on_startup(_startup_until_stopped, name="hold")
            .build()
        )
        # Private: the first run, spawned; nothing signals it
        launched = lambda: wait_until(lambda: server._run is not None, DUE)  # noqa: E731
        stopper = threading.Thread(
            target=lambda: launched() and server.stop(timeout=5.0)
        )
        stopper.start()
        try:
            with pytest.raises(StartError, match="stopped while starting"):
                server.start_subprocess()
        finally:
            stopper.join(30.0)

        assert not stopper.is_alive(), "stop() still blocks"
        assert not server.is_running
        assert server.process is None

    def test_a_stop_during_the_childs_startup_fails_the_start(
        self, rt: Runtime
    ) -> None:
        """stop() once the child runs its startup callbacks: uvicorn binds and
        the run is ready after it, but the start fails all the same."""
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(DUE)  # the timeout is the failure path
            hold = functools.partial(_signal_then_hold, listener.getsockname()[1])
            server = _build_server(rt).with_on_startup(hold, name="hold").build()

            def stop_in_startup() -> None:
                listener.accept()[0].close()
                server.stop(timeout=5.0)

            stopper = threading.Thread(target=stop_in_startup)
            stopper.start()
            try:
                with pytest.raises(StartError, match="stopped while starting"):
                    server.start_subprocess()
            finally:
                stopper.join(30.0)

        assert not stopper.is_alive(), "stop() still blocks"
        assert not server.is_running


class TestFailedStart:
    @pytest.mark.parametrize(
        "restarts",
        [{"auto_restart": False}, {"restart_delay": 0.0}],
        ids=["no-restart", "default-restart"],
    )
    def test_a_server_that_cannot_bind_fails_its_start(
        self, rt: Runtime, restarts: dict[str, Any]
    ) -> None:
        """Its port taken, the server's child fails to start: start_subprocess()
        raises, and nothing is left running, a restart already spawned included."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            server = _build_server(rt, port=port, **restarts).build()

            with pytest.raises(StartError) as raised:
                server.start_subprocess()

        name = f"uvicorn-{NAME}"
        assert name in str(raised.value)
        assert not server.is_running
        assert server.process is None
        tasks = rt._tree._tasks.values()
        live = [t for t in tasks if t.name == name and not t.ended]
        assert live == []  # Private: a run of it still in the runtime
