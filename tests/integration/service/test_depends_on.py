# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's depends_on: it starts once those it names are ready, ends
before them (test_stop_order.py has more), and a cycle is refused."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerFullError,
    SchedulerPolicy,
    StoppedError,
    Target,
    TaskKind,
)
from appinfra.runtime import Config as RuntimeConfig
from appinfra.service import (
    DependencyCycleError,
    DependencyError,
    NotReadyError,
    Services,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, AsyncTier, Probe, Tier


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: two process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


def one_worker(rt: Runtime) -> Scheduler:
    """The runtime's spawner: room for one sync task."""
    policy = SchedulerPolicy(max_workers=1, max_threads=1)
    return Scheduler(rt, policy, kind=TaskKind.PROCESS)


def recv_all(steps: Chan[str], count: int) -> list[str]:
    return [steps.recv(timeout=DUE) for _ in range(count)]


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    with Runtime(lg, spawner=workers) as runtime:
        yield runtime


@pytest.fixture
def local(rt: Runtime) -> Iterator[Services]:
    """Services on threads: a service waiting for another holds no worker."""
    services = Services.start(rt)
    yield services
    assert services.cancel().join(DUE)


def test_each_starts_once_those_it_depends_on_are_ready_and_stops_before_them(
    local: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    web = local.spawn(Tier(lg, "web", steps, depends_on=("api", "db")))
    local.spawn(Tier(lg, "api", steps, depends_on=("db",)))
    local.spawn(Tier(lg, "db", steps))
    web.wait_ready(DUE)
    started = [step for step in recv_all(steps, 6) if step.endswith("setup")]
    assert started == ["db setup", "api setup", "web setup"]
    assert local.cancel().join(DUE)
    assert recv_all(steps, 3) == ["web finalize", "api finalize", "db finalize"]


@pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
@pytest.mark.parametrize("kind", [Tier, AsyncTier])
def test_in_other_processes_readiness_is_told_across(
    rt: Runtime, lg: Logger, kind: type[Tier] | type[AsyncTier], target: Target
) -> None:
    services = Services.start(rt)
    steps: Chan[str] = Chan(None)
    api = services.spawn(kind(lg, "api", steps, depends_on=("db",)), target=target)
    services.spawn(kind(lg, "db", steps), target=target)
    api.wait_ready(DUE)
    assert recv_all(steps, 4)[0] == "db setup"
    assert services.cancel().join(DUE)
    assert recv_all(steps, 2) == ["api finalize", "db finalize"]


def test_services_waiting_for_one_take_no_place(lg: Logger) -> None:
    """Room for one in all: a dependent, spawned first, would take it. Let go
    once that is ready, each is past the limit."""
    config = RuntimeConfig(default_target=Target.SCHED)
    with Runtime(lg, config, spawner=one_worker) as rt:
        services = Services.start(rt)
        steps: Chan[str] = Chan(None)
        waiting = [
            services.spawn(Tier(lg, f"api{n}", steps, depends_on=("db",)))
            for n in range(3)
        ]
        services.spawn(Tier(lg, "db", steps)).wait_ready(DUE)
        for task in waiting:
            with pytest.raises(SchedulerFullError):
                task.wait(DUE)
        assert recv_all(steps, 2) == ["db setup", "db run"]
        assert services.cancel().join(DUE)


def test_the_service_closing_a_cycle_is_refused_before_its_setup(
    local: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    a = local.spawn(Tier(lg, "a", steps, depends_on=("b",)))
    b = local.spawn(Tier(lg, "b", steps, depends_on=("a",)))
    with pytest.raises(DependencyCycleError) as raised:
        b.wait_ready(DUE)
    assert raised.value.cycle == ["b", "a", "b"]
    with pytest.raises(StoppedError):  # stopped before it started
        b.wait(DUE)
    assert len(steps) == 0
    # b was never taken: a waits on, and starts after a b that closes no cycle
    local.spawn(Tier(lg, "b", steps))
    a.wait_ready(DUE)
    assert recv_all(steps, 3)[0] == "b setup"


def test_a_dependency_failing_its_setup_fails_its_dependent(
    local: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    api = local.spawn(Tier(lg, "api", steps, depends_on=("db",)))
    local.spawn(Probe(lg, "db", steps, setup_error=RuntimeError("no disk")))
    with pytest.raises(DependencyError) as raised:
        api.wait_ready(DUE)
    assert raised.value.dependency == "db"
    with pytest.raises(StoppedError):  # stopped before it started
        api.wait(DUE)
    assert recv_all(steps, 1) == ["setup"]  # db's; api ran nothing


def test_one_waiting_at_the_stop_ends_without_its_setup(
    local: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    api = local.spawn(Tier(lg, "api", steps, depends_on=("db",)))
    assert local.cancel().join(DUE)
    with pytest.raises(NotReadyError) as raised:
        api.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, StoppedError)
    assert len(steps) == 0
