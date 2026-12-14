# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services on a runtime whose SCHED tasks run in process workers: what its
manager owns, and its stop."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    TaskKind,
    TaskState,
)
from appinfra.service import (
    Config,
    DuplicateServiceError,
    NotReadyError,
    Services,
    StartTimeoutError,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, Probe


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    with Runtime(lg, spawner=workers) as runtime:
        yield runtime


@pytest.fixture
def services(rt: Runtime) -> Iterator[Services]:
    services = Services.start(rt, Config(stop_timeout=DUE))
    yield services
    assert services.cancel().join(DUE)


def test_a_stop_of_the_services_stops_each_service(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, park=True))
    task.wait_ready(DUE)
    services.cancel()
    assert services.wait(DUE) is None
    assert not task.alive()
    assert [steps.recv(timeout=DUE) for _ in range(3)] == ["setup", "run", "teardown"]
    with pytest.raises(RuntimeError):
        services.spawn(Probe(lg, "late", steps))


def test_a_second_service_of_a_name_is_stopped(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    first = services.spawn(Probe(lg, "svc", steps, park=True))
    first.wait_ready(DUE)
    second = services.spawn(Probe(lg, "svc", steps, park=True))
    with pytest.raises(DuplicateServiceError):
        second.wait_ready(DUE)
    assert second.join(DUE)
    assert first.alive()


def test_a_name_is_free_once_its_service_ended(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    assert services.spawn(Probe(lg, "svc", steps, value=1)).wait(DUE) == 1
    again = services.spawn(Probe(lg, "svc", steps, park=True))
    again.wait_ready(DUE)


def test_one_not_ready_within_the_start_timeout_is_stopped(
    rt: Runtime, lg: Logger
) -> None:
    # The deadline is the subject: a short one, the path expected to pass it
    services = Services.start(rt, Config(start_timeout=0.05, stop_timeout=DUE))
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, never_ready=True, park=True))
    with pytest.raises(StartTimeoutError):
        task.wait_ready(DUE)
    assert task.join(DUE)
    assert task.state is TaskState.SUCCEEDED  # its run returned on the stop
    assert services.cancel().join(DUE)


def test_a_worker_dying_before_the_service_is_ready_fails_its_readiness(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, dies_in="setup"))
    with pytest.raises(NotReadyError):
        task.wait_ready(DUE)
    with pytest.raises(ProcessExitError):
        task.wait(DUE)


def test_a_worker_dying_mid_run_fails_the_service(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    go: Chan[None] = Chan(None)
    probe = Probe(lg, "svc", steps, announces=True, dies_in="run", go=go)
    task = services.spawn(probe)
    task.wait_ready(DUE)
    go.send(None)
    with pytest.raises(ProcessExitError):
        task.wait(DUE)
    assert task.state is TaskState.FAILED
