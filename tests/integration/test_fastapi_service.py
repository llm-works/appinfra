# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A FastAPI server as one of the services of a Services: what
ServerBuilder.build_service() makes, in this process and in a subprocess."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from collections.abc import Iterator
from typing import Any

import pytest
import requests

from appinfra.log import Logger
from appinfra.runtime import Factory, Runtime, Target, TaskState
from appinfra.service import NotReadyError, Service, Services
from tests.helpers.crash import crash
from tests.helpers.runtime import local_config

pytest.importorskip("fastapi")

from fastapi import Request  # noqa: E402  # after the skip

from appinfra.app.fastapi import ServerBuilder, StartError  # noqa: E402

pytestmark = pytest.mark.usefixtures("uvicorn_loggers")

NAME = "test-service"
# Seconds a run may take to start or end; reached only on a failure
DUE = 30.0


def _ping(request: Request) -> str:
    """A route answered where the server runs, with the logger it has there."""
    request.app.state.lg.debug("pinged")
    return "pong"


async def _ask(request: Request) -> str:
    """A route answered by the inbox. Module-level: it crosses to the subprocess."""
    return await request.app.state.ipc_channel.submit("ping")


class _Beside(Service):
    """Records in *seen* what the server's port answers as this one ends."""

    default_target = Target.LOCAL

    def __init__(self, name: str, url: str, seen: list[str], *needs: str) -> None:
        self._name, self._url, self._seen = name, url, seen
        self.depends_on = needs

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.stopping.wait()
        try:
            answer = requests.get(f"{self._url}/ping", timeout=DUE).json()
        except requests.ConnectionError:
            answer = "refused"
        self._seen.append(f"{self._name}: {answer}")


@pytest.fixture
def services() -> Iterator[Services]:
    with Runtime(Logger(NAME), local_config()) as rt:
        yield Services.start(rt)


@pytest.fixture
def builder() -> Any:
    """A builder of a server on a port that was free."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    return (
        ServerBuilder(Logger(NAME), "api")
        .with_host("127.0.0.1")
        .with_port(port)
        .with_restart_delay(0.0)
        .routes.with_route("/ping", _ping)
        .with_route("/ask", _ask)
        .done()
    )


def _url(builder: Any) -> str:
    return f"http://127.0.0.1:{builder._api.port}"


@pytest.mark.parametrize("subprocess", [False, True], ids=["in-process", "subprocess"])
def test_it_starts_and_stops_in_its_place_among_them(
    services: Services, builder: Any, subprocess: bool
) -> None:
    """After what it needs has started and before that stops; the other way
    round for what needs it."""
    if subprocess:
        builder.subprocess.with_ipc()
    seen: list[str] = []
    services.spawn(_Beside("client", _url(builder), seen, "api"))
    services.spawn(builder.build_service(depends_on=("store",)))
    services.spawn(_Beside("store", _url(builder), seen))
    services.wait_ready("client", DUE)

    assert services.cancel().join(DUE)

    assert seen == ["client: pong", "store: refused"]


def test_a_stop_ends_one_still_starting(
    services: Services,
    builder: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its startup callback cancelled, which uvicorn reports as no error: a
    thread cannot be killed."""
    uvicorn_log = logging.getLogger("uvicorn.error")
    monkeypatch.setattr(uvicorn_log, "handlers", [caplog.handler])
    starting = threading.Event()

    async def never_done(app: Any) -> None:
        starting.set()
        await asyncio.Event().wait()

    run = services.spawn(builder.with_on_startup(never_done).build_service())
    assert starting.wait(DUE)

    assert run.cancel(DUE).join(DUE)
    assert run.state is TaskState.STOPPED
    assert [r for r in caplog.records if r.name.startswith("uvicorn")] == []


def test_a_crashed_subprocess_is_restarted_and_asks_the_same_inbox(
    services: Services, builder: Any
) -> None:
    service = builder.subprocess.with_ipc().done().build_service()
    inbox = service.inbox

    def answer() -> None:
        for key, request in inbox:
            inbox.reply(key, f"{request} answered")

    answering = threading.Thread(target=answer, daemon=True)
    answering.start()
    try:
        services.spawn(service)
        run = services.wait_ready("api", DUE)
        assert run.process is not None
        crash(run.process)
        again = services.current("api", after=run, timeout=DUE)
        assert again is not None
        again.wait_ready(DUE)

        answered = requests.get(f"{_url(builder)}/ask", timeout=DUE)
        assert answered.json() == "ping answered"
    finally:
        inbox.close()
        answering.join(DUE)
    assert not answering.is_alive()


@pytest.mark.parametrize("target", [Target.LOCAL, Target.SCHED])
def test_one_with_ipc_does_not_run_where_other_tasks_do(
    builder: Any, target: Target
) -> None:
    """Its logging would replace theirs: the program's, or a worker's."""
    service = builder.subprocess.with_ipc().done().build_service()

    with Factory(Logger(NAME)).runtime() as rt:
        run = Services.start(rt).spawn(service, target=target)
        with pytest.raises(NotReadyError) as raised:
            run.wait_ready(DUE)

    assert "runs in a process of its own" in str(raised.value.__cause__)


def test_one_that_cannot_serve_leaves_the_others_running(
    services: Services, builder: Any
) -> None:
    beside = services.spawn(_Beside("beside", _url(builder), []))
    builder.with_auto_restart(False)
    with socket.create_server(("127.0.0.1", builder._api.port)):
        run = services.spawn(builder.build_service())

        with pytest.raises(StartError, match="uvicorn did not start"):
            run.wait(DUE)

    assert beside.alive()
