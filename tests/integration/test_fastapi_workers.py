# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A FastAPI server of several uvicorn workers on one port, each a service of
its own: as a Server, and as one of the services of a Services."""

from __future__ import annotations

import functools
import os
import signal
import socket
import sys
import threading
import warnings
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import requests

from appinfra.log import Logger
from appinfra.runtime import Runtime, Target, TaskState
from appinfra.service import Service, Services
from tests.helpers.crash import crash
from tests.helpers.runtime import local_config
from tests.helpers.server import pids_of
from tests.helpers.wait import wait_until

pytest.importorskip("fastapi")

from fastapi import Request  # noqa: E402  # after the skip

from appinfra.app.fastapi import ServerBuilder, StartError  # noqa: E402
from appinfra.app.fastapi.runtime import workers as runtime_workers  # noqa: E402

pytestmark = pytest.mark.usefixtures("uvicorn_loggers")

NAME = "test-workers"
HOST = "127.0.0.1"
# Seconds a run may take to start or end; reached only on a failure
DUE = 30.0


def _hold(port: int) -> str:
    """Tell the test on *port* which worker this is, and block it until the
    test lets go: another request is then another worker's."""
    me = f"{os.getpid()}/{threading.get_ident()}"
    with socket.create_connection((HOST, port), timeout=DUE) as test:
        test.sendall(me.encode())
        test.recv(1)
    return me


# The routes are module-level: they cross to the workers' processes
async def _ping() -> str:
    return "pong"


async def _held(port: int) -> str:
    return _hold(port)


async def _held_ask(port: int, request: Request) -> list[str]:
    """Which worker this is, and what the inbox answers it."""
    me = _hold(port)
    return [me, await request.app.state.ipc_channel.submit(me)]


async def _fail(_app: Any) -> None:
    raise RuntimeError("no database")


async def _start_unless_broken(place: Path, _app: Any) -> None:
    """Count the start in *place*; fail once a file "broken" is there."""
    with (place / "starts").open("a") as starts:
        starts.write("x")
    if (place / "broken").exists():
        raise RuntimeError("no database")


async def _start_held(port: Path, _app: Any) -> None:
    """Once the test has written a port to the file, start only as it lets go."""
    if port.exists():
        _hold(int(port.read_text()))


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(Logger(NAME), local_config()) as runtime:
        yield runtime


def _builder(workers: int, target: Target = Target.ISOLATED, port: int = 0) -> Any:
    return (
        ServerBuilder(Logger(NAME), "api")
        .with_host(HOST)
        .with_port(port)
        .with_restart_delay(0.0)
        .uvicorn.with_workers(workers, target=target)
        .done()
        .routes.with_route("/ping", _ping)
        .with_route("/held", _held)
        .with_route("/held-ask", _held_ask)
        .done()
    )


@pytest.fixture
def free_port() -> int:
    """A port that was free: a service does not tell which one port 0 became."""
    with socket.create_server((HOST, 0)) as free:
        return int(free.getsockname()[1])


def _ask_all(port: int, path: str, workers: int) -> tuple[list[str], list[Any]]:
    """Who the *workers* are, each held at one request of *path*, then what
    they answer."""
    with (
        socket.create_server((HOST, 0)) as listener,
        ThreadPoolExecutor(workers) as asking,
    ):
        listener.settimeout(DUE)
        url = f"http://{HOST}:{port}{path}?port={listener.getsockname()[1]}"
        answers: list[Future[Any]] = []
        held: list[socket.socket] = []
        try:
            for _ in range(workers):
                answers.append(asking.submit(requests.get, url, timeout=DUE))
                held.append(listener.accept()[0])
            who = [conn.recv(100).decode() for conn in held]
        finally:
            for conn in held:
                conn.close()  # lets its worker go
        return who, [answer.result().json() for answer in answers]


def _ping_of(server: Any) -> Any:
    return requests.get(f"http://{HOST}:{server.port}/ping", timeout=DUE).json()


@contextmanager
def _blocking_start(server: Any) -> Iterator[Future[None]]:
    """server.start() on a thread, once it serves; stopped on the way out."""
    with ThreadPoolExecutor(1) as starting:
        started = starting.submit(server.start)
        try:
            assert wait_until(lambda: server.port != 0, DUE)
            yield started
        finally:
            server.stop()


class TestServing:
    @pytest.mark.parametrize("target", [Target.ISOLATED, Target.LOCAL])
    def test_four_serve_on_one_port(self, target: Target) -> None:
        """In processes of their own, or on threads of this one."""
        server = _builder(4, target).build()
        server.start_subprocess()
        try:
            who, answers = _ask_all(server.port, "/held", 4)
            assert server.is_running
            pids = pids_of(server)
        finally:
            server.stop()

        assert len(set(who)) == 4 and answers == who
        serving = {int(w.partition("/")[0]) for w in who}
        apart = target is Target.ISOLATED
        assert (serving, len(serving)) == ((pids, 4) if apart else ({os.getpid()}, 1))
        assert server.processes == [] and not server.is_running

    def test_one_inbox_answers_each_its_own(self) -> None:
        server = _builder(2).subprocess.with_ipc().done().build()
        server.start_subprocess()

        def answer() -> None:
            for key, request in server.inbox:
                server.inbox.reply(key, f"for {request}")

        answering = threading.Thread(target=answer, daemon=True)
        answering.start()
        try:
            who, answers = _ask_all(server.port, "/held-ask", 2)
        finally:
            server.stop()
            server.inbox.close()
            answering.join(DUE)

        assert len(set(who)) == 2
        assert answers == [[me, f"for {me}"] for me in who]

    def test_their_processes_log_to_the_log_file(self, tmp_path: Path) -> None:
        """Without IPC too."""
        log = tmp_path / "api.log"
        builder = _builder(2).subprocess.with_log_file(str(log)).done()
        server = builder.uvicorn.with_log_level("info").done().build()
        server.start_subprocess()
        try:
            pids = pids_of(server)
        finally:
            server.stop()

        started = log.read_text().count("Started server process")
        assert (len(pids), started) == (2, 2)

    def test_one_service_starts_and_stops_as_a_whole(
        self, rt: Runtime, free_port: int
    ) -> None:
        """What depends on it starts once all serve, and ends before any stops."""
        url, seen = f"http://{HOST}:{free_port}/ping", []

        class Client(Service):
            name = "client"
            depends_on = ("api",)
            default_target = Target.LOCAL

            def run(self) -> None:
                seen.extend(_ask_all(free_port, "/held", 2)[0])
                self.ready()
                self.stopping.wait()
                seen.append(requests.get(url, timeout=DUE).json())

            announces_ready = True

        services = Services.start(rt)
        services.spawn(Client())
        services.spawn(_builder(2, port=free_port).build_service())
        services.wait_ready("client", DUE)
        assert services.cancel().join(DUE)

        assert len(set(seen[:2])) == 2 and seen[2:] == ["pong"]
        with pytest.raises(requests.ConnectionError):
            requests.get(url, timeout=DUE)

    def test_retired_it_ends(self, rt: Runtime, free_port: int) -> None:
        """A retire() is no cancel: the workers are not told by it."""
        server = _builder(2, port=free_port).build_service()
        run = Services.start(rt).spawn(server)
        run.wait_ready(DUE)

        server.retire()

        assert run.join(DUE) and run.state is TaskState.SUCCEEDED
        with pytest.raises(requests.ConnectionError):
            requests.get(f"http://{HOST}:{free_port}/ping", timeout=DUE)


class TestRestarts:
    def test_the_others_serve_while_one_is_down(self) -> None:
        server = _builder(2).with_restart_delay(60.0).build()
        server.start_subprocess()
        try:
            killed, other = server.processes
            crash(killed)
            assert wait_until(lambda: len(server.processes) == 1, DUE)

            assert _ping_of(server) == "pong"
            assert pids_of(server) == {other.detail().pid}
        finally:
            server.stop()

    def test_the_others_serve_while_one_starts_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The socket they share stays non-blocking: another's event loop would
        hang in its next accept()."""
        shared: list[socket.socket] = []
        opens = runtime_workers._open  # Private
        monkeypatch.setattr(
            runtime_workers, "_open", lambda c: shared.extend(opens(c)) or shared
        )
        port = tmp_path / "port"
        startup = functools.partial(_start_held, port)
        server = _builder(2).with_on_startup(startup, name="startup").build()
        server.start_subprocess()
        try:
            with socket.create_server((HOST, 0)) as listener:
                listener.settimeout(DUE)
                port.write_text(str(listener.getsockname()[1]))
                crash(server.processes[0])
                with listener.accept()[0]:  # its replacement, in its startup
                    assert not any(os.get_blocking(s.fileno()) for s in shared)
                    assert _ping_of(server) == "pong"
        finally:
            server.stop()

    @pytest.mark.parametrize("ends", ["killed", "told to end", "at its request limit"])
    def test_one_that_ends_is_replaced(self, ends: str) -> None:
        """A clean end too, as uvicorn does; the port stays the same."""
        builder = _builder(2)
        if ends == "at its request limit":
            builder.uvicorn.with_limit_max_requests(1)
        server = builder.build()
        server.start_subprocess()
        try:
            before, port = pids_of(server), server.port
            if ends == "at its request limit":
                assert _ping_of(server) == "pong"
            else:
                process = server.processes[0]
                sent = signal.SIGKILL if ends == "killed" else signal.SIGTERM
                os.kill(process.detail().pid, sent)

            assert wait_until(
                lambda: len(pids_of(server)) == 2 and pids_of(server) != before, DUE
            )
            assert _ping_of(server) == "pong" and server.port == port
        finally:
            server.stop()

    def test_the_server_ends_once_the_last_has_given_up(self, tmp_path: Path) -> None:
        """Not before; start() then raises the failure, without another round
        of restarts for the server as a whole."""
        starts = tmp_path / "starts"
        startup = functools.partial(_start_unless_broken, tmp_path)
        builder = _builder(2).with_max_restarts(1)
        server = builder.with_on_startup(startup, name="startup").build()
        with _blocking_start(server) as started:
            first, last = server.processes
            (tmp_path / "broken").touch()

            crash(first)
            assert wait_until(lambda: starts.stat().st_size == 3, DUE)
            assert _ping_of(server) == "pong" and not started.done()

            crash(last)
            assert isinstance(started.exception(DUE), StartError)
        assert starts.stat().st_size == 4
        assert not server.is_running


class TestStart:
    def test_a_start_that_fails_leaves_nothing(self, free_port: int) -> None:
        """All are to serve at first: one that cannot fails the start, and the
        port is free again."""
        server = _builder(2, port=free_port).with_on_startup(_fail).build()

        with pytest.raises(StartError, match="no database|startup failed"):
            server.start_subprocess()

        assert server.processes == []
        socket.create_server((HOST, free_port)).close()

    def test_a_taken_port_fails_it(self) -> None:
        with socket.create_server((HOST, 0)) as taken:
            port = taken.getsockname()[1]
            with pytest.raises(StartError, match=f"did not start on {HOST}:{port}"):
                _builder(2, port=port).build().start_subprocess()


class TestBuild:
    @pytest.fixture
    def switching(self) -> Iterator[None]:
        """Threads that take turns often enough to meet in a short stretch."""
        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-5)
        yield
        sys.setswitchinterval(interval)

    @pytest.mark.usefixtures("switching")
    def test_apps_built_at_once_keep_the_warning_filters(self) -> None:
        """FastAPI swaps the process's filters as it makes a route: built at
        once, one app's swap would undo another's."""
        servers = [_builder(1).build() for _ in range(200)]
        before = list(warnings.filters)

        with ThreadPoolExecutor(4) as threads:
            apps = list(threads.map(lambda server: server.app, servers))

        assert len(apps) == 200 and warnings.filters == before


class TestStop:
    def test_it_gives_each_the_whole_timeout(self) -> None:
        """Not the share a cancel leaves two levels down, here next to nothing."""
        with Runtime(Logger(NAME), local_config(stop_timeout=0.001)) as rt:
            builder = _builder(2).subprocess.with_ipc().with_runtime(rt).done()
            server = builder.build()
            server.start_subprocess()
            processes = server.processes

            server.stop(timeout=DUE)

        assert [p.detail().exitcode for p in processes] == [0, 0]

    def test_a_blocking_start_returns(self) -> None:
        """Without IPC too: nothing but the workers setting puts it in processes."""
        server = _builder(2).build()
        with _blocking_start(server) as started:
            assert _ping_of(server) == "pong"
            server.stop()
            assert started.result(DUE) is None
        assert server.processes == []

    @pytest.fixture
    def interruptible(self) -> Iterator[None]:
        """Ctrl-C raises, as at a terminal: a background job, as make check
        runs the tests, ignores it."""
        before = signal.signal(signal.SIGINT, signal.default_int_handler)
        yield
        signal.signal(signal.SIGINT, before)

    @pytest.mark.usefixtures("interruptible")
    @pytest.mark.parametrize("workers", [1, 2])
    def test_ctrl_c_ends_a_blocking_start(self, workers: int) -> None:
        """A terminal sends it to the server's processes too: a worker it ends
        is not started again as the program stops."""
        builder = _builder(workers)
        if workers == 1:
            builder.subprocess.with_ipc()
        server, ended = builder.build(), threading.Event()

        def ctrl_c() -> None:
            assert wait_until(lambda: server._follower is not None, DUE)  # Private
            for pid in pids_of(server):
                os.kill(pid, signal.SIGINT)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            if not ended.wait(DUE):
                server.stop()  # else start() would block for good

        with ThreadPoolExecutor(1) as terminal:
            sent = terminal.submit(ctrl_c)
            try:
                with pytest.raises(KeyboardInterrupt):
                    server.start()
            finally:
                ended.set()
            sent.result(DUE)
        assert server.processes == [] and not server.is_running
