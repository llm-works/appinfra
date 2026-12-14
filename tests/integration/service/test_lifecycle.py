# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task on a Scheduler's process workers: setup(), run(),
teardown(), and its readiness."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    Target,
    TaskDone,
    TaskKind,
    TaskState,
)
from appinfra.service import NotReadyError, Service, SetupError
from appinfra.service.task import ServiceTask, spawn
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, AsyncProbe, Probe, Ticks


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


@pytest.fixture
def scope(lg: Logger) -> Iterator[Scope[ServiceTask]]:
    """A scope of service tasks on a runtime whose SCHED tasks run in workers."""
    with (
        Runtime(lg, spawner=workers) as rt,
        Scope(rt, task_type=ServiceTask, timeout=DUE) as services,
    ):
        yield services


def started(scope: Scope[ServiceTask], service: Service) -> ServiceTask:
    """*service*'s task, spawned in *scope* on a worker."""
    return spawn(scope, service, Target.SCHED, Chan[TaskDone](None))


def recv_all(steps: Chan[str], count: int) -> list[str]:
    return [steps.recv(timeout=DUE) for _ in range(count)]


def test_a_service_runs_until_stopped_then_tears_down(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = started(scope, Probe(lg, "svc", steps, value=7, park=True))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    assert task.name == "svc" and task.state is TaskState.RUNNING
    task.cancel()
    assert task.wait(DUE) == 7
    assert steps.recv(timeout=DUE) == "teardown"


def test_one_that_announces_is_ready_once_it_says_so(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = started(scope, Probe(lg, "svc", steps, announces=True, park=True))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)


def test_one_stopped_during_setup_never_runs(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = started(scope, Probe(lg, "svc", steps, setup_waits=True))
    assert steps.recv(timeout=DUE) == "setup"
    task.cancel()
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    with pytest.raises(NotReadyError):
        task.wait_ready(DUE)
    assert steps.recv(timeout=DUE) == "teardown"  # setup() returned


def test_a_failed_setup_fails_the_task_and_skips_the_teardown(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = started(scope, Probe(lg, "svc", steps, setup_error=OSError("no db")))
    with pytest.raises(SetupError, match="svc: setup failed: no db"):
        task.wait(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, SetupError)
    assert steps.recv(timeout=DUE) == "setup"
    assert len(steps) == 0


def test_a_run_that_fails_before_it_is_ready_fails_its_readiness(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    probe = Probe(lg, "svc", steps, announces=True, value=ValueError("bad"))
    task = started(scope, probe)
    with pytest.raises(ValueError, match="bad"):
        task.wait(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, ValueError)
    assert recv_all(steps, 3) == ["setup", "run", "teardown"]


def test_a_failed_teardown_leaves_the_outcome(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = started(scope, Probe(lg, "svc", steps, value=3, teardown_error=OSError()))
    assert task.wait(DUE) == 3
    assert task.state is TaskState.SUCCEEDED


def test_an_async_service_runs_on_the_loop(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = started(scope, AsyncProbe(lg, "svc", steps, value=5))
    task.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    task.cancel()
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED
    assert steps.recv(timeout=DUE) == "teardown"


def test_a_scheduled_service_ticks_until_stopped(
    scope: Scope[ServiceTask], lg: Logger
) -> None:
    steps: Chan[str] = Chan(1)
    task = started(scope, Ticks(lg, "svc", steps, interval=0))
    assert recv_all(steps, 2) == ["tick", "tick"]
    task.cancel()
    assert task.join(DUE)
