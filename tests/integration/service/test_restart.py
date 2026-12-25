# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services restarted by their Services as their policies say."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskKind,
    TaskState,
    this_task,
)
from appinfra.service import Config, NotReadyError, RestartPolicy, Services
from tests.helpers.lg import quiet_lg
from tests.helpers.service import (
    DUE,
    AsyncVanishes,
    Crashes,
    CrashesAlone,
    Probe,
    TurnsCancel,
    Vanishes,
)

NOW = RestartPolicy(delay=0.0)
ISOLATED = Target.ISOLATED


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers, for services sent to SCHED."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    with Runtime(lg, spawner=workers) as rt:
        yield rt


@pytest.fixture
def services(rt: Runtime) -> Iterator[Services]:
    services = Services.start(rt, Config(target=Target.LOCAL))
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
    # It returns at its stop, as a polling service does: a stop all the same
    first = services.spawn(Crashes(lg, "api", steps, go), target=target, restart=ALWAYS)
    go.send("ready")
    first.wait_ready(DUE)
    assert first.cancel().join(DUE)
    assert services.current("api", after=first, timeout=DUE) is None


def runs_again(
    services: Services,
    lg: Logger,
    target: Target,
    value: Exception | None,
    cancel: Callable[[Task], Any],
    restart: RestartPolicy = ALWAYS,
) -> bool:
    """Whether a run follows one that *cancel* cancels in its finalize(),
    which then ends at once; its run() raised *value*, or returned."""
    steps: Chan[str] = Chan(None)
    hold: Chan[None] = Chan(None)
    probe = Probe(lg, "api", steps, value=value, hold=hold)
    first = services.spawn(probe, target=target, restart=restart)
    assert [steps.recv(timeout=DUE) for _ in range(3)][-1] == "finalize"
    cancel(first)
    hold.send(None)
    assert first.join(DUE)
    after = services.current("api", after=first, timeout=DUE)
    hold.close()  # a run that follows ends too
    return after is not None


HOWS = pytest.mark.parametrize("value", [RuntimeError("its own"), None], ids=repr)
TARGETS = pytest.mark.parametrize("target", list(Target))


@HOWS
@TARGETS
def test_a_run_cancelled_as_it_finalizes_is_not_restarted(
    services: Services, lg: Logger, target: Target, value: Exception | None
) -> None:
    assert not runs_again(services, lg, target, value, Task.cancel)


def test_nor_is_a_failed_one_its_scheduler_stops(
    rt: Runtime, services: Services, lg: Logger
) -> None:
    def stop_scheduler(_: Task) -> None:
        assert rt.spawner is not None
        rt.spawner.cancel()

    # A restart would be due only after the wait for it: it is never scheduled
    late = RestartPolicy(delay=2 * DUE)
    value = RuntimeError("its own")
    assert not runs_again(services, lg, Target.SCHED, value, stop_scheduler, late)


def in_a_child(
    lg: Logger,
    target: Target,
    value: Exception | None,
    ids: Chan[int] | None,
    cancelled: Chan[None],
) -> bool:
    """A process task's call: runs_again() on a Services of its own, the run
    cancelled here or, given *ids*, by who gets its id there."""

    def elsewhere(task: Task) -> None:
        assert ids is not None
        ids.send(task.id)
        cancelled.recv(timeout=DUE)

    services = Services.start(this_task(), Config())
    cancel = Task.cancel if ids is None else elsewhere
    again = runs_again(services, lg, target, value, cancel)
    assert services.cancel().join(DUE)
    return again


@HOWS
@TARGETS
def test_nor_is_one_whose_services_is_in_a_process_task(
    rt: Runtime, lg: Logger, target: Target, value: Exception | None
) -> None:
    args = (lg, target, value, None, Chan[None](1))
    # Longer than the child's own waits: what fails there is told here
    assert not rt.spawn(in_a_child, *args, target=ISOLATED).wait(2 * DUE)


@HOWS
@TARGETS
def test_nor_is_that_one_cancelled_from_the_main_process(
    rt: Runtime, lg: Logger, target: Target, value: Exception | None
) -> None:
    ids: Chan[int] = Chan(1)
    cancelled: Chan[None] = Chan(1)
    with Scope(rt) as scope:
        args = (lg, target, value, ids, cancelled)
        child = scope.spawn(in_a_child, *args, target=ISOLATED)
        run_id = ids.recv(timeout=DUE)
        (run,) = [task for task in scope.tasks if task.id == run_id]
        run.cancel()
        cancelled.send(None)
        assert not child.wait(2 * DUE)


def test_a_service_removed_ends_and_is_not_restarted(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    services.spawn(Crashes(lg, "api", steps, go), target=LOCAL, restart=ALWAYS)
    go.send("ready")
    task = services.wait_ready("api", DUE)
    assert services.remove("api") is task
    assert task.join(DUE)
    assert services.current("api", timeout=DUE) is None


@pytest.mark.parametrize(
    ("raised", "state"),
    [
        (RuntimeError("its own"), TaskState.FAILED),
        (StoppedError(), TaskState.SUCCEEDED),
    ],
)
@TARGETS
def test_one_that_retires_is_not_restarted(
    services: Services,
    lg: Logger,
    target: Target,
    raised: Exception,
    state: TaskState,
) -> None:
    """Though its run then fails; one that ends on its stop has not failed."""
    probe = Probe(lg, "api", Chan(None), retires_in="run", value=raised)
    first = services.spawn(probe, target=target, restart=ALWAYS)
    assert services.current("api", after=first, timeout=DUE) is None
    assert first.state is state


@pytest.mark.parametrize("vanishes", [Vanishes, AsyncVanishes])
def test_nor_is_one_whose_process_dies_as_it_has_retired(
    services: Services, lg: Logger, vanishes: type[Vanishes]
) -> None:
    first = services.spawn(vanishes(lg, "api"), target=ISOLATED, restart=ALWAYS)
    assert services.current("api", after=first, timeout=DUE) is None


def test_one_retired_from_another_thread_ends_its_wait_and_returns(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    api = Crashes(lg, "api", steps, go)
    first = services.spawn(api, target=LOCAL, restart=ALWAYS)
    steps.recv(timeout=DUE)
    api.retire()
    assert services.current("api", after=first, timeout=DUE) is None
    assert first.state is TaskState.SUCCEEDED


@pytest.mark.parametrize("raised", [None, StoppedError()])
@pytest.mark.parametrize("step", ["setup", "run"])
def test_one_cancelled_once_it_has_retired_is_stopped(
    services: Services, lg: Logger, step: str, raised: Exception | None
) -> None:
    """However the step it retired in then ends, as any run cancelled in it."""
    told: Chan[str] = Chan(None)
    go: Chan[None] = Chan(None)
    ends = {"setup_error" if step == "setup" else "value": raised}
    probe = Probe(lg, "api", told, retires_in=step, go=go, **ends)
    task = services.spawn(probe, target=LOCAL)
    while told.recv(timeout=DUE) != step:
        pass
    assert probe.stopping.wait(DUE)  # it has retired
    task.cancel()
    go.send(None)
    assert task.join(DUE)
    assert task.state is TaskState.STOPPED


@pytest.mark.parametrize("step", ["setup", "run"])
def test_so_is_an_async_one_that_raises_its_cancel_as_a_stop(
    services: Services, lg: Logger, step: str
) -> None:
    told: Chan[str] = Chan(None)
    task = services.spawn(TurnsCancel(lg, "api", told, step), target=LOCAL)
    told.recv(timeout=DUE)
    assert task.cancel().join(DUE)
    assert task.state is TaskState.STOPPED


def test_one_failed_before_it_retires_stays_so(services: Services, lg: Logger) -> None:
    """On another task's stop, and retired by its finalize()."""
    raised = StoppedError("another's")
    probe = Probe(lg, "api", Chan(None), retires_in="finalize", value=raised)
    first = services.spawn(probe, target=ISOLATED, restart=ALWAYS)
    assert services.current("api", after=first, timeout=DUE) is None
    assert first.state is TaskState.FAILED


@pytest.mark.parametrize(
    ("raised", "steps"), [(None, ["setup", "finalize"]), (StoppedError(), ["setup"])]
)
def test_one_that_retires_in_setup_never_runs(
    services: Services, lg: Logger, raised: Exception | None, steps: list[str]
) -> None:
    told: Chan[str] = Chan(None)
    probe = Probe(lg, "api", told, retires_in="setup", setup_error=raised)
    first = services.spawn(probe, target=ISOLATED, restart=ALWAYS)
    assert services.current("api", after=first, timeout=DUE) is None
    assert [told.recv(timeout=DUE) for _ in steps] == steps
    assert first.state is TaskState.SUCCEEDED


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


def test_one_that_retires_once_replaced_ends_the_service(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    """Though twice: from a thread that outlived its run, on that run's service."""
    made: list[Crashes] = []

    def make() -> Crashes:
        made.append(Crashes(lg, "api", steps, go))
        return made[-1]

    services.spawn(make, target=LOCAL, restart=NOW)
    for _ in range(2):
        steps.recv(timeout=DUE)
        go.send("fail")
    steps.recv(timeout=DUE)
    last = services.current("api", timeout=DUE)
    made[0].retire()
    assert services.current("api", after=last, timeout=DUE) is None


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


def test_a_stopped_services_forgets_its_manager_s_thread(services: Services) -> None:
    assert services.cancel().join(DUE)
    # A thread given its id later is no restart's factory
    assert services._thread == []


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
