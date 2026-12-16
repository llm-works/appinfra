# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services restarted by their Services as their policies say."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Target,
    TaskKind,
    this_task,
)
from appinfra.service import Config, NotReadyError, RestartPolicy, Services
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, Crashes, CrashesAlone, Probe

NOW = RestartPolicy(delay=0.0)
ISOLATED = Target.ISOLATED


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers, for services sent to SCHED."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def services(lg: Logger) -> Iterator[Services]:
    with Runtime(lg, spawner=workers) as rt:
        services = Services.start(rt, Config(target=Target.LOCAL, stop_timeout=DUE))
        yield services
        assert services.cancel().join(DUE)


@pytest.fixture
def steps() -> Chan[int]:
    return Chan(None)


@pytest.fixture
def go() -> Chan[str]:
    return Chan(None)


def test_a_service_runs_in_a_process_of_its_own(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    task = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED)
    go.send("ready")
    task.wait_ready(DUE)
    assert steps.recv(timeout=DUE) != os.getpid()


def test_a_run_that_dies_runs_again_under_its_name(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    first = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED, restart=NOW)
    go.send("ready")
    assert services.wait_ready("api", DUE) is first
    pid = steps.recv(timeout=DUE)
    go.send("die")
    second = services.current("api", after=first, timeout=DUE)
    assert second is not None and second is not first
    assert steps.recv(timeout=DUE) not in (pid, os.getpid())
    go.send("ready")
    assert services.wait_ready("api", DUE) is second
    with pytest.raises(ProcessExitError):
        first.wait(0)


def test_a_run_never_ready_is_restarted_too(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    first = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED, restart=NOW)
    steps.recv(timeout=DUE)
    go.send("die")  # before it was ever ready
    steps.recv(timeout=DUE)  # the next run
    go.send("ready")
    assert services.wait_ready("api", DUE) is not first


def test_past_the_limit_it_is_not_ready(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    once = RestartPolicy(delay=0.0, max_restarts=1)
    first = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED, restart=once)
    steps.recv(timeout=DUE)
    go.send("die")
    last = services.current("api", after=first, timeout=DUE)
    assert last is not None
    steps.recv(timeout=DUE)
    go.send("die")
    # Through its own task: the manager may take its end before any lookup
    with pytest.raises(NotReadyError) as raised:
        last.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, ProcessExitError)
    assert services.current("api", after=last, timeout=DUE) is None
    with pytest.raises(NotReadyError):
        services.wait_ready("api", DUE)


def test_a_service_s_class_can_give_its_target_and_restarts(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    first = services.spawn(CrashesAlone(lg, "api", steps, go))
    pid = steps.recv(timeout=DUE)
    assert pid != os.getpid()
    go.send("die")
    assert steps.recv(timeout=DUE) not in (pid, os.getpid())
    assert services.current("api", after=first, timeout=DUE) is not None


LOCAL = Target.LOCAL
ALWAYS = RestartPolicy(on="always", delay=0.0)


@pytest.mark.parametrize("target", [LOCAL, ISOLATED, Target.SCHED])
def test_a_run_cancelled_on_its_own_is_not_restarted(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str], target: Target
) -> None:
    # It returns at its stop, as a polling service does: a stop all the same;
    # in a worker or a process of its own, its telling so comes before its end too
    first = services.spawn(Crashes(lg, "api", steps, go), target=target, restart=ALWAYS)
    go.send("ready")
    first.wait_ready(DUE)
    assert first.cancel().join(DUE)
    assert services.current("api", after=first, timeout=DUE) is None


def test_a_service_removed_ends_and_is_not_restarted(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    services.spawn(Crashes(lg, "api", steps, go), target=LOCAL, restart=ALWAYS)
    go.send("ready")
    task = services.wait_ready("api", DUE)
    assert services.remove("api", timeout=DUE) is task
    assert task.join(DUE)
    assert services.current("api", timeout=DUE) is None


def test_a_factory_makes_the_service_of_each_run(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    made: list[Crashes] = []

    def make() -> Crashes:
        made.append(Crashes(lg, "api", steps, go))
        return made[-1]

    first = services.spawn(make, target=LOCAL, restart=NOW)
    steps.recv(timeout=DUE)
    go.send("fail")
    steps.recv(timeout=DUE)  # the next run, on the next service made
    assert len(made) == 2
    assert services.current("api", after=first, timeout=DUE) is not None
    assert made[1].stopping is not made[0].stopping  # its own run began on it


def test_a_factory_asking_its_services_fails_its_restart_at_once(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    calls: list[None] = []
    asked: list[BaseException] = []

    def make() -> Crashes:
        calls.append(None)
        if len(calls) > 1:  # a restart's: on the manager's own task
            try:
                services.current("api", timeout=DUE)
            except Exception as e:
                asked.append(e)
                raise
        return Crashes(lg, "api", steps, go)

    once = RestartPolicy(delay=0.0, max_restarts=1)
    services.spawn(make, target=LOCAL, restart=once)
    steps.recv(timeout=DUE)
    go.send("fail")
    with pytest.raises(NotReadyError):
        services.wait_ready("api", DUE)
    assert [type(e) for e in asked] == [RuntimeError]


def test_a_task_of_another_runtime_with_the_manager_s_id_is_answered(
    services: Services, lg: Logger
) -> None:
    asked: dict[int, object] = {}

    def ask() -> None:
        try:
            asked[this_task().id] = services.current("db", timeout=DUE)
        except Exception as e:
            asked[this_task().id] = e

    # Another root runtime numbers its tasks from 1 too: one gets the manager's id
    with Runtime(lg) as other:
        while max(asked, default=0) < services.id:
            assert other.spawn(ask, target=LOCAL).join(DUE)
    assert asked[services.id] is None  # never spawned, not refused


def test_spawn_s_arguments_win_over_the_class_s(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    never = RestartPolicy(max_restarts=0)
    alone = CrashesAlone(lg, "api", steps, go)
    first = services.spawn(alone, target=LOCAL, restart=never)
    assert steps.recv(timeout=DUE) == os.getpid()  # here, not in a process
    go.send("fail")
    assert services.current("api", after=first, timeout=DUE) is None


def test_a_restart_policy_of_another_type_is_refused(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    with pytest.raises(TypeError):
        services.spawn(Crashes(lg, "api", steps, go), restart="always")  # type: ignore[arg-type]


def test_a_setup_failing_once_stopped_is_not_restarted(
    services: Services, lg: Logger
) -> None:
    told: Chan[str] = Chan(None)
    down = RuntimeError("down")
    probe = Probe(lg, "api", told, setup_waits=True, setup_error=down)
    first = services.spawn(probe, target=LOCAL, restart=NOW)
    assert told.recv(timeout=DUE) == "setup"
    assert first.cancel().join(DUE)  # its setup() fails on the stop
    assert services.current("api", after=first, timeout=DUE) is None
