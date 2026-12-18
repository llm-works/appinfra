# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task on a Scheduler's process workers: setup(), run(),
finalize(), and its readiness."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    TaskKind,
    TaskState,
)
from appinfra.service import Config, NotReadyError, Service, Services, SetupError
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, AsyncProbe, Probe, Ticks


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


@pytest.fixture
def services(lg: Logger) -> Iterator[Services]:
    """Services on a runtime whose SCHED tasks run in workers."""
    with Runtime(lg, spawner=workers) as rt:
        services = Services.start(rt, Config(stop_timeout=DUE))
        yield services
        assert services.cancel().join(DUE)


def recv_all(steps: Chan[str], count: int) -> list[str]:
    return [steps.recv(timeout=DUE) for _ in range(count)]


def test_a_service_runs_until_stopped_then_finalizes(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, value=7, park=True))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    assert task.name == "svc" and task.state is TaskState.RUNNING
    task.cancel()
    # Its run returns on the stop, and the stop ends the task, as it ends an
    # async service's
    with pytest.raises(StoppedError):
        task.wait(DUE)
    assert steps.recv(timeout=DUE) == "finalize"


def test_one_that_announces_is_ready_once_it_says_so(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, announces=True, park=True))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)


def test_one_stopped_during_setup_never_runs(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, setup_waits=True))
    assert steps.recv(timeout=DUE) == "setup"
    task.cancel()
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    with pytest.raises(NotReadyError):
        task.wait_ready(DUE)
    assert steps.recv(timeout=DUE) == "finalize"  # setup() returned


def test_a_failed_setup_fails_the_task_and_skips_the_finalize(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, setup_error=OSError("no db")))
    with pytest.raises(SetupError, match="svc: setup failed: no db"):
        task.wait(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, SetupError)
    assert steps.recv(timeout=DUE) == "setup"
    assert len(steps) == 0


def test_a_run_that_fails_before_it_is_ready_fails_its_readiness(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    probe = Probe(lg, "svc", steps, announces=True, value=ValueError("bad"))
    task = services.spawn(probe)
    with pytest.raises(ValueError, match="bad"):
        task.wait(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, ValueError)
    assert recv_all(steps, 3) == ["setup", "run", "finalize"]


def test_a_failed_finalize_leaves_the_outcome(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    probe = Probe(lg, "svc", steps, value=3, finalize_error=OSError())
    task = services.spawn(probe)
    assert task.wait(DUE) == 3
    assert task.state is TaskState.SUCCEEDED


_set_up: contextvars.ContextVar[str] = contextvars.ContextVar("set_up", default="no")


class _SetsUp(Service):
    """Sets a ContextVar in setup(); run() returns what it reads."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "svc"

    def setup(self) -> None:
        _set_up.set("yes")

    def run(self) -> str:
        return _set_up.get()


def test_a_sync_service_s_steps_share_one_context(
    services: Services, lg: Logger
) -> None:
    assert services.spawn(_SetsUp(lg)).wait(DUE) == "yes"


def test_an_async_service_runs_on_the_loop(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(AsyncProbe(lg, "svc", steps, value=5))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    assert steps.recv(timeout=DUE) == "finalize"


def test_a_scheduled_service_ticks_until_stopped(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(1)
    task = services.spawn(Ticks(lg, "svc", steps, interval=0))
    assert recv_all(steps, 2) == ["tick", "tick"]
    task.cancel()
    assert task.join(DUE)
