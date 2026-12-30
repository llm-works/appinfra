# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services on a runtime whose SCHED tasks run in process workers: what its
manager owns, and its stop."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    After,
    Chan,
    Pool,
    PoolFullError,
    ProcessExitError,
    Promise,
    Runtime,
    Scheduler,
    SchedulerFullError,
    SchedulerPolicy,
    Scope,
    Spawner,
    StoppedError,
    Target,
    TaskKind,
    TaskState,
    this_task,
)
from appinfra.runtime import Config as RuntimeConfig
from appinfra.runtime.core.thread import _ThreadTask
from appinfra.service import (
    DuplicateServiceError,
    NotReadyError,
    RestartPolicy,
    Service,
    Services,
)
from appinfra.service.messages import READY
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, LetsGo, Probe, SlowFinalize, Stubborn, Tier


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


def one_worker(rt: Runtime) -> Scheduler:
    """The runtime's spawner: room for one sync service."""
    policy = SchedulerPolicy(max_workers=1, max_threads=1)
    return Scheduler(rt, policy, kind=TaskKind.PROCESS)


def in_workers(**fields: Any) -> RuntimeConfig:
    """A runtime's config whose tasks run in its spawner's workers."""
    return RuntimeConfig(default_target=Target.SCHED, **fields)


def recv_all(steps: Chan[str], count: int) -> list[str]:
    return [steps.recv(timeout=DUE) for _ in range(count)]


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    with Runtime(lg, in_workers(), spawner=workers) as runtime:
        yield runtime


@pytest.fixture
def services(rt: Runtime) -> Iterator[Services]:
    services = Services.start(rt)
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
    assert [steps.recv(timeout=DUE) for _ in range(3)] == ["setup", "run", "finalize"]
    with pytest.raises(RuntimeError):
        services.spawn(Probe(lg, "late", steps))


@pytest.mark.parametrize("depends_on", [None, "db", ("db", 1)])
def test_a_spawn_failing_on_its_service_leaves_no_task_behind(
    services: Services, lg: Logger, depends_on: object
) -> None:
    probe = Probe(lg, "svc", Chan(None))
    probe.depends_on = depends_on  # type: ignore[assignment]
    with pytest.raises(TypeError):
        services.spawn(probe)
    assert services._services.tasks == ()


def test_a_second_service_of_a_name_is_refused_before_its_setup(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    first = services.spawn(Probe(lg, "svc", steps, park=True))
    first.wait_ready(DUE)
    assert recv_all(steps, 2) == ["setup", "run"]
    second = services.spawn(Probe(lg, "svc", steps, park=True))
    with pytest.raises(DuplicateServiceError):
        second.wait_ready(DUE)
    with pytest.raises(StoppedError):  # stopped before it started
        second.wait(DUE)
    assert second.state is TaskState.STOPPED
    assert first.alive()
    assert len(steps) == 0  # the second ran nothing of its own


@pytest.mark.parametrize("round", range(10))
def test_of_two_spawned_at_once_under_one_name_one_runs(
    rt: Runtime, lg: Logger, round: int
) -> None:
    # On threads, both join as fast as they can: the race is the subject
    services = Services.start(rt)
    steps: Chan[str] = Chan(None)
    probes = [Probe(lg, "svc", steps, park=True) for _ in range(2)]
    tasks = [services.spawn(probe, target=Target.LOCAL) for probe in probes]
    outcomes = []
    for task in tasks:
        try:
            task.wait_ready(DUE)
            outcomes.append("ready")
        except DuplicateServiceError:
            outcomes.append("refused")
    assert sorted(outcomes) == ["ready", "refused"]
    assert recv_all(steps, 2) == ["setup", "run"]
    assert services.cancel().join(DUE)
    assert recv_all(steps, 1) == ["finalize"] and len(steps) == 0


def test_a_stop_does_not_cut_a_local_async_finalize_short(
    rt: Runtime, lg: Logger
) -> None:
    # On the runtime's loop, a stop cancels the coroutine where it awaits
    services = Services.start(rt)
    steps: Chan[str] = Chan(None)
    go: Chan[None] = Chan(None)
    task = services.spawn(SlowFinalize(lg, "svc", steps, go), target=Target.LOCAL)
    assert steps.recv(timeout=DUE) == "finalize"  # run() has returned
    task.cancel()
    go.send(None, timeout=DUE)
    assert steps.recv(timeout=DUE) == "finalized"
    assert task.join(DUE)
    assert services.cancel().join(DUE)


def test_a_wait_on_a_service_pending_at_the_stop_ends(lg: Logger) -> None:
    with Runtime(lg, in_workers(), spawner=one_worker) as rt:
        services = Services.start(Pool(rt, 1), scope=Scope(rt))
        steps: Chan[str] = Chan(None)
        services.spawn(Probe(lg, "first", steps, park=True)).wait_ready(DUE)
        pending = services.spawn(Probe(lg, "pending", steps, park=True))
        waiting = rt.spawn(pending.wait_ready, DUE, target=Target.LOCAL)
        assert services.cancel().join(DUE)
        with pytest.raises(NotReadyError):
            waiting.wait(DUE)


def test_a_service_past_the_schedulers_limit_fails(lg: Logger) -> None:
    """With the scheduler's error, its spawn() having returned."""
    with Runtime(lg, in_workers(), spawner=one_worker) as rt:
        services = Services.start(rt)
        steps: Chan[str] = Chan(None)
        services.spawn(Tier(lg, "first", steps)).wait_ready(DUE)
        refused = services.spawn(Tier(lg, "second", steps))
        with pytest.raises(NotReadyError):
            refused.wait_ready(DUE)
        with pytest.raises(SchedulerFullError, match="max_threads=1"):
            refused.wait(DUE)
        assert recv_all(steps, 2) == ["first setup", "first run"]
        assert services.cancel().join(DUE)


def test_behind_a_pool_it_starts_as_one_ends_instead(lg: Logger) -> None:
    with Runtime(lg, in_workers(), spawner=one_worker) as rt:
        services = Services.start(Pool(rt, 1), scope=Scope(rt))
        steps: Chan[str] = Chan(None)
        first = services.spawn(Tier(lg, "first", steps))
        first.wait_ready(DUE)
        second = services.spawn(Tier(lg, "second", steps))
        assert recv_all(steps, 2) == ["first setup", "first run"]
        first.cancel()
        second.wait_ready(DUE)
        assert recv_all(steps, 3) == ["first finalize", "second setup", "second run"]
        assert services.cancel().join(DUE)


def test_a_service_ignoring_the_stop_is_killed_after_the_cancels_timeout(
    lg: Logger,
) -> None:
    # The cancel's timeout is the subject: a short one, the path expected to
    # pass it. A worker's thread cannot be ended: the kill makes the task
    # lost, at once with no kill_timeout
    with Runtime(lg, in_workers(kill_timeout=0), spawner=workers) as rt:
        services = Services.start(rt)
        steps: Chan[str] = Chan(None)
        task = services.spawn(Stubborn(lg, "stubborn", steps))
        task.wait_ready(DUE)
        assert steps.recv(timeout=DUE) == "run"
        assert services.cancel(0.2).join(DUE)
        assert task.join(DUE) and task.lost


@pytest.mark.parametrize(
    ("stop_timeout", "timeout"),
    [(0.2, None), (DUE, 0.2), (DUE, 0.0)],
    ids=["runtime-default", "given", "at-once"],
)
def test_a_service_removed_ignoring_its_stop_is_killed_after_the_timeout(
    lg: Logger, stop_timeout: float, timeout: float | None
) -> None:
    # The timeout is the subject: a short one, the path expected to pass it.
    # The Services runs on: only the service removed is killed
    config = in_workers(kill_timeout=0, stop_timeout=stop_timeout)
    with Runtime(lg, config, spawner=workers) as rt:
        services = Services.start(rt)
        steps: Chan[str] = Chan(None)
        task = services.spawn(Stubborn(lg, "stubborn", steps))
        task.wait_ready(DUE)
        assert steps.recv(timeout=DUE) == "run"
        assert services.remove("stubborn", timeout=timeout) is task
        assert task.join(DUE) and task.lost
        assert services.alive()
        assert services.cancel().join(DUE)


@pytest.mark.parametrize("timeout", [-1.0, float("nan")])
def test_a_removal_timeout_out_of_range_is_refused(
    services: Services, timeout: float
) -> None:
    with pytest.raises(ValueError, match="a timeout must be a number of seconds"):
        services.remove("svc", timeout=timeout)


def test_a_name_is_free_once_its_service_ended(services: Services, lg: Logger) -> None:
    steps: Chan[str] = Chan(None)
    assert services.spawn(Probe(lg, "svc", steps, value=1)).wait(DUE) == 1
    again = services.spawn(Probe(lg, "svc", steps, park=True))
    again.wait_ready(DUE)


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


def test_a_service_is_awaited_ready_in_a_coroutine(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, park=True))
    asyncio.run(task.await_ready())
    failed = services.spawn(Probe(lg, "bad", steps, setup_error=OSError()))
    with pytest.raises(NotReadyError):
        asyncio.run(failed.await_ready())


@pytest.mark.parametrize("limit", [1, 3])
def test_a_pool_of_n_runs_n_services(lg: Logger, limit: int) -> None:
    """Their manager takes none of its slots."""
    with Runtime(lg) as rt:
        services = Services.start(Pool(rt, limit), scope=Scope(rt))
        steps: Chan[str] = Chan(None)
        tasks = [services.spawn(Tier(lg, f"s{n}", steps)) for n in range(limit + 1)]
        for task in tasks[:limit]:
            task.wait_ready(DUE)
        assert tasks[limit].state is TaskState.PENDING
        tasks[0].cancel()
        tasks[limit].wait_ready(DUE)
        assert services.cancel().join(DUE)


def test_a_service_past_a_pools_capacity_fails(lg: Logger) -> None:
    """With the pool's error, its spawn() having returned; a restart as well,
    which counts as a failed run."""
    with Runtime(lg) as rt:
        pool, free = Pool(rt, 1, capacity=0), Promise[None]()
        services = Services.start(pool, scope=Scope(rt))
        steps: Chan[str] = Chan(None)
        over: Promise[None] = Promise()
        made: list[Tier] = []

        class Ends(Tier):
            def run(self) -> None:
                over.wait(DUE)

        def makes() -> Tier:
            if made:  # the restart's: the slot its last run left is taken
                pool.spawn(free.wait, DUE)
            made.append(Ends(lg, "svc", steps))
            return made[-1]

        once = RestartPolicy(on="always", delay=0.0, max_restarts=1)
        first = services.spawn(makes, restart=once)
        first.wait_ready(DUE)
        with pytest.raises(PoolFullError):
            services.spawn(Tier(lg, "other", steps)).wait(DUE)
        over.settle(None)
        second = services.current("svc", after=first, timeout=DUE)
        assert second is not None
        with pytest.raises(PoolFullError):
            second.wait(DUE)
        assert services.current("svc", after=second, timeout=DUE) is None
        free.settle(None)
        assert services.cancel().join(DUE)


def test_a_services_is_a_task_of_the_scope_it_is_started_in(lg: Logger) -> None:
    """The scope's cancel stops its services, and its join waits for them."""
    with Runtime(lg) as rt:
        scope = Scope(rt)
        services = Services.start(Pool(rt, 1), scope=scope)
        service = services.spawn(Tier(lg, "svc", Chan[str](None)))
        service.wait_ready(DUE)
        assert services in scope.tasks
        assert scope.cancel().join(DUE)
        assert not services.alive() and not service.alive()


class Nests(Service):
    """Spawns a task of its own, and runs *inner* in a Services of its own."""

    announces_ready = True
    default_target = Target.LOCAL

    def __init__(self, lg: Logger, name: str, inner: Service) -> None:
        self._lg, self._name, self._inner = lg, name, inner

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        me = this_task()
        me.spawn(lambda: this_task().stop.wait(DUE), name="task", target=Target.LOCAL)
        inner = Services.start(me).spawn(self._inner, target=Target.LOCAL)
        inner.wait_ready(DUE)
        self.ready()
        self.stopping.wait(DUE)


def test_its_tasks_are_the_services_runs_alone(services: Services, lg: Logger) -> None:
    """Not a task a service spawned; those of a Services in one of them too."""
    inner = Tier(lg, "inner", Chan[str](None))
    services.spawn(Nests(lg, "outer", inner)).wait_ready(DUE)
    assert [task.name for task in services.tasks] == ["outer", "inner"]


def test_a_start_on_a_spawner_that_owns_nothing_needs_a_scope(rt: Runtime) -> None:
    with pytest.raises(TypeError, match="needs scope="):
        Services.start(Pool(rt, 1))


@pytest.mark.parametrize("given", [False, True], ids=["alone", "as scope= too"])
def test_a_start_on_a_scope_is_refused(rt: Runtime, given: bool) -> None:
    scope: Any = Scope(rt)
    with pytest.raises(TypeError, match="a Scope as scope="):
        Services.start(scope, scope=scope if given else None)


@pytest.mark.parametrize("make", [lambda rt: rt, lambda rt: "x"], ids=["rt", "str"])
def test_a_start_takes_no_other_thing_for_a_scope(rt: Runtime, make: Any) -> None:
    with pytest.raises(TypeError, match="scope must be a Scope"):
        Services.start(Pool(rt, 1), scope=make(rt))


def test_a_start_on_an_event_loop_is_refused(rt: Runtime) -> None:
    """start() waits for its manager to run, which would block the loop:
    refused every time, not only when the manager is slow."""

    async def start() -> None:
        Services.start(rt)

    with pytest.raises(RuntimeError, match="event loop"):
        asyncio.run(start())


@pytest.mark.parametrize("gate", ["pool", "after"])
def test_a_spawner_that_holds_the_services_back_does_not_hold_their_start(
    lg: Logger, gate: str
) -> None:
    free: Promise[None] = Promise()
    with Runtime(lg) as rt:
        spawner: Spawner = After(rt, free) if gate == "after" else Pool(rt, 1)
        if gate == "pool":
            spawner.spawn(free.wait, DUE)  # holds its one slot
        services = Services.start(spawner, scope=Scope(rt))
        service = services.spawn(Tier(lg, "svc", Chan[str](None)))
        # Answered by the manager: it runs, and has let the service go
        assert services.current("svc", timeout=DUE) == service
        assert service.state is TaskState.PENDING
        free.settle(None)
        service.wait_ready(DUE)
        assert services.cancel().join(DUE)


def test_a_start_whose_manager_ends_before_it_ran_raises(
    lg: Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = _ThreadTask.launch

    def stopped_first(task: _ThreadTask) -> None:
        task.cancel()  # ahead of its thread, as a cancel of the runtime may come
        launch(task)

    with Runtime(lg) as rt:
        monkeypatch.setattr(_ThreadTask, "launch", stopped_first)  # Private
        with pytest.raises(RuntimeError, match="the Services ended before it started"):
            Services.start(rt)


def test_an_interrupted_start_leaves_no_manager(
    lg: Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C in its wait: the caller has no handle to stop the manager with."""

    def interrupted(*_: Any) -> None:
        raise KeyboardInterrupt

    with Runtime(lg) as rt:
        scope = Scope(rt)
        monkeypatch.setattr("appinfra.service.services.select", interrupted)
        with pytest.raises(KeyboardInterrupt):
            Services.start(rt, scope=scope)
        assert scope.join(DUE)


def test_a_wait_after_the_services_stopped_tells_how_the_service_ended(
    rt: Runtime, lg: Logger
) -> None:
    services = Services.start(rt)
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, setup_waits=True))
    assert steps.recv(timeout=DUE) == "setup"
    assert services.cancel().join(DUE)
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert isinstance(raised.value.__cause__, StoppedError)


def test_a_worker_lets_go_of_the_readiness_once_ready(
    services: Services, lg: Logger
) -> None:
    # Held, a readiness keeps its export on the worker's link for the whole run
    steps: Chan[str] = Chan(None)
    task = services.spawn(LetsGo(lg, "svc", steps))
    assert recv_all(steps, 2) == ["held", "released"]
    task.wait_ready(DUE)
    assert task._ready is READY  # the handle let go of its own too


def test_a_ready_service_that_ended_is_still_ready(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, value=1))
    assert task.wait(DUE) == 1
    task.wait_ready(DUE)


def test_a_run_returning_before_it_announced_was_never_ready(
    services: Services, lg: Logger
) -> None:
    steps: Chan[str] = Chan(None)
    task = services.spawn(Probe(lg, "svc", steps, never_ready=True, value=1))
    assert task.wait(DUE) == 1
    with pytest.raises(NotReadyError) as raised:
        task.wait_ready(DUE)
    assert raised.value.__cause__ is None
