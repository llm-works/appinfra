# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services on a runtime whose SCHED tasks run in process workers: what its
manager owns, and its stop."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Pool,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    StopSignal,
    Target,
    TaskKind,
    TaskState,
)
from appinfra.runtime import Config as RuntimeConfig
from appinfra.service import (
    Config,
    DuplicateServiceError,
    NotReadyError,
    Services,
)
from appinfra.service.messages import READY
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, LetsGo, Probe, SlowFinalize, Stubborn, Tier
from tests.helpers.wait import wait_until


def workers(rt: Runtime) -> Scheduler:
    """The runtime's spawner: process workers."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


def one_worker(rt: Runtime) -> Scheduler:
    """The runtime's spawner: one process worker, so a second service queues."""
    return Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.PROCESS)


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
def services(rt: Runtime) -> Iterator[Services]:
    services = Services.start(rt, Config())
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
    services = Services.start(rt, Config(target=Target.LOCAL))
    steps: Chan[str] = Chan(None)
    tasks = [services.spawn(Probe(lg, "svc", steps, park=True)) for _ in range(2)]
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
    services = Services.start(rt, Config(target=Target.LOCAL))
    steps: Chan[str] = Chan(None)
    go: Chan[None] = Chan(None)
    task = services.spawn(SlowFinalize(lg, "svc", steps, go))
    assert steps.recv(timeout=DUE) == "finalize"  # run() has returned
    task.cancel()
    go.send(None, timeout=DUE)
    assert steps.recv(timeout=DUE) == "finalized"
    assert task.join(DUE)
    assert services.cancel().join(DUE)


def test_a_wait_on_a_service_queued_at_the_stop_ends(lg: Logger) -> None:
    with Runtime(lg, spawner=one_worker) as rt:
        services = Services.start(rt, Config())
        steps: Chan[str] = Chan(None)
        services.spawn(Probe(lg, "first", steps, park=True)).wait_ready(DUE)
        queued = services.spawn(Probe(lg, "queued", steps, park=True))
        waiting = rt.spawn(queued.wait_ready, DUE, target=Target.LOCAL)
        assert services.cancel().join(DUE)
        with pytest.raises(NotReadyError):
            waiting.wait(DUE)


def test_a_sync_service_past_the_workers_slots_starts_as_one_frees(
    lg: Logger,
) -> None:
    # One worker, one sync slot: the second waits for it, not refused
    with Runtime(lg, spawner=one_worker) as rt:
        services = Services.start(rt, Config())
        steps: Chan[str] = Chan(None)
        first = services.spawn(Tier(lg, "first", steps))
        first.wait_ready(DUE)
        queued = services.spawn(Tier(lg, "queued", steps))
        assert recv_all(steps, 2) == ["first setup", "first run"]
        first.cancel()
        queued.wait_ready(DUE)
        assert recv_all(steps, 3) == ["first finalize", "queued setup", "queued run"]
        assert services.cancel().join(DUE)


def test_a_service_ignoring_the_stop_is_killed_after_the_cancels_timeout(
    lg: Logger,
) -> None:
    # The cancel's timeout is the subject: a short one, the path expected to
    # pass it. A worker's thread cannot be ended: the kill makes the task
    # lost, at once with no kill_timeout
    with Runtime(lg, RuntimeConfig(kill_timeout=0), spawner=workers) as rt:
        services = Services.start(rt, Config())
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
    config = RuntimeConfig(kill_timeout=0, stop_timeout=stop_timeout)
    with Runtime(lg, config, spawner=workers) as rt:
        services = Services.start(rt, Config())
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


def test_a_pool_the_services_is_started_on_bounds_its_services_too(lg: Logger) -> None:
    with Runtime(lg) as rt:
        config = Config(target=Target.LOCAL)
        services = Services.start(Pool(rt, 3), config, scope=Scope(rt))
        steps: Chan[str] = Chan(None)
        tasks = [services.spawn(Tier(lg, f"s{n}", steps)) for n in range(3)]
        tasks[0].wait_ready(DUE)
        tasks[1].wait_ready(DUE)
        assert tasks[2].state is TaskState.PENDING  # the manager holds a slot
        tasks[0].cancel()
        tasks[2].wait_ready(DUE)
        assert services.cancel().join(DUE)


def test_a_services_is_a_task_of_the_scope_it_is_started_in(lg: Logger) -> None:
    """The scope's cancel stops its services, and its join waits for them."""
    with Runtime(lg) as rt:
        scope = Scope(rt)
        config = Config(target=Target.LOCAL)
        services = Services.start(Pool(rt, 2), config, scope=scope)
        service = services.spawn(Tier(lg, "svc", Chan[str](None)))
        service.wait_ready(DUE)
        assert services in scope.tasks
        assert scope.cancel().join(DUE)
        assert not services.alive() and not service.alive()


def test_a_start_on_a_spawner_that_owns_nothing_needs_a_scope(rt: Runtime) -> None:
    pool = Pool(rt, 1)
    with pytest.raises(TypeError, match="needs scope="):
        Services.start(pool, Config(target=Target.LOCAL))
    assert pool.spawn(int).join(DUE)  # the slot is free: no manager took it


@pytest.mark.parametrize("given", [False, True], ids=["alone", "as scope= too"])
def test_a_start_on_a_scope_is_refused(rt: Runtime, given: bool) -> None:
    scope: Any = Scope(rt)
    with pytest.raises(TypeError, match="a Scope as scope="):
        Services.start(
            scope, Config(target=Target.LOCAL), scope=scope if given else None
        )


@pytest.mark.parametrize("make", [lambda rt: rt, lambda rt: "x"], ids=["rt", "str"])
def test_a_start_takes_no_other_thing_for_a_scope(rt: Runtime, make: Any) -> None:
    pool = Pool(rt, 1)
    with pytest.raises(TypeError, match="scope must be a Scope"):
        Services.start(pool, Config(target=Target.LOCAL), scope=make(rt))
    assert pool.spawn(int).join(DUE)  # the slot is free: no manager took it


def test_a_start_on_an_event_loop_is_refused(rt: Runtime) -> None:
    """start() waits for its manager to run, which would block the loop:
    refused every time, not only when the manager is slow."""

    async def start() -> None:
        Services.start(rt, Config(target=Target.LOCAL))

    with pytest.raises(RuntimeError, match="event loop"):
        asyncio.run(start())


def test_a_start_its_spawner_holds_back_returns_once_the_manager_runs(
    lg: Logger,
) -> None:
    held = threading.Event()
    steps: Chan[str] = Chan(None)
    with Runtime(lg) as rt:
        pool = Pool(rt, 2)  # the manager's slot, and its service's
        holders = [pool.spawn(held.wait) for _ in range(2)]  # set in the finally below
        started: Chan[Services] = Chan(1)
        config = Config(target=Target.LOCAL)
        starter = threading.Thread(
            target=lambda: started.send(
                Services.start(pool, config, scope=Scope(rt), timeout=DUE)
            )
        )
        starter.start()
        try:
            assert wait_until(lambda: len(pool._pending) == 1, DUE)  # Private: queued
            with pytest.raises(TimeoutError):
                started.recv(timeout=0)  # start() waits for its manager
        finally:
            held.set()
        services = started.recv(timeout=DUE)
        starter.join(DUE)
        assert not starter.is_alive()
        assert all(holder.join(DUE) for holder in holders)
        services.spawn(Tier(lg, "svc", steps)).wait_ready(DUE)
        assert services.cancel().join(DUE)


@pytest.mark.parametrize("given_up", ["timeout", "stop"])
def test_a_start_its_spawner_cannot_run_gives_up(lg: Logger, given_up: str) -> None:
    """Its manager is cancelled, not left pending for the slot."""
    held = threading.Event()
    with Runtime(lg) as rt:
        pool, scope = Pool(rt, 1), Scope(rt)
        config = Config(target=Target.LOCAL)
        holder = pool.spawn(held.wait, DUE)
        try:
            if given_up == "timeout":
                # The slot is held, so the manager cannot run: no wait needed
                with pytest.raises(TimeoutError):
                    Services.start(pool, config, scope=scope, timeout=0)
            else:
                stop = StopSignal()
                stop.set()
                with pytest.raises(StoppedError):
                    Services.start(pool, config, scope=scope, stop=stop)
        finally:
            held.set()
        assert holder.join(DUE)
        assert pool.spawn(int).join(DUE)  # the slot is free: no manager took it


def test_a_start_whose_manager_ends_before_it_ran_raises(lg: Logger) -> None:
    held = threading.Event()
    raised: Chan[BaseException | None] = Chan(1)

    def start(pool: Pool, scope: Scope) -> None:
        config = Config(target=Target.LOCAL)
        try:
            Services.start(pool, config, scope=scope, timeout=DUE)
        except BaseException as e:
            raised.send(e)
        else:
            raised.send(None)

    with Runtime(lg) as rt:
        pool = Pool(rt, 1)
        holder = pool.spawn(held.wait)
        starter = threading.Thread(target=start, args=(pool, Scope(rt)))
        starter.start()
        try:
            assert wait_until(lambda: len(pool._pending) == 1, DUE)  # Private: queued
            rt.cancel()  # the manager, pending, ends without its call
            error = raised.recv(timeout=DUE)
        finally:
            held.set()
            starter.join(DUE)
        assert not starter.is_alive()
        assert holder.join(DUE)
    assert isinstance(error, RuntimeError)
    assert "the Services ended before it started" in str(error)


def test_a_wait_after_the_services_stopped_tells_how_the_service_ended(
    rt: Runtime, lg: Logger
) -> None:
    services = Services.start(rt, Config())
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
