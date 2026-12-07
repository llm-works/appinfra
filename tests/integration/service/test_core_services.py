# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: services as tasks on a spawner, managed by one task.

Each test runs with the services on the runtime itself, and on a Scheduler,
which places them in worker processes. Probes are module level, so they pickle,
and report over process Chans."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import gc
import threading
import traceback
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    NotRunningError,
    Runtime,
    Scheduler,
    StoppedError,
    this_task,
    uninterrupted,
)
from appinfra.service import (
    AsyncService,
    Handle,
    HealthConfig,
    ScheduledService,
    Service,
    Services,
    WorkerHooks,
)
from appinfra.service.errors import (
    CycleError,
    DependencyNotRunningError,
    HealthTimeoutError,
    RunError,
    SetupError,
)
from appinfra.service.manager import Manager
from appinfra.service.registry import Registry
from appinfra.service.state import State
from tests.helpers.service.probes import (
    DUE,
    AsyncProbe,
    Deaf,
    Gated,
    Probe,
    Sick,
    drain,
    within_due,
)
from tests.helpers.wait import wait_until


class Nameless(Service):
    """Its name raises: a service the manager cannot read."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        raise RuntimeError("no name")

    def run(self) -> None:
        """Never runs."""


class NeverStarts:
    """Depends on a service never spawned: taken in, it waits and never runs,
    so a refusal that fails leaves nothing running to hang the test."""

    @property
    def depends_on(self) -> list[str]:
        return ["never-spawned"]


class ScheduledAsync(NeverStarts, ScheduledService, AsyncService):
    """Both kinds at once: run, its tick loop would block the event loop."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "scheduled-async"

    def tick(self) -> None:
        """Never ticks."""


class ScheduledOwnRun(NeverStarts, ScheduledService):
    """Overrides the run() ScheduledService implements."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "scheduled-own-run"

    def tick(self) -> None:
        """Never ticks."""

    def run(self) -> None:
        """Not the tick loop."""


class UninterruptedRun(NeverStarts, AsyncService):
    """Its run is marked as one a stop does not cancel."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "uninterrupted"

    @uninterrupted
    async def run(self) -> None:
        """Never runs."""


class RaisesForeignStop(Service):
    """Its run raises a StoppedError though nothing stopped it, as one
    another service's wait raised and the run let through."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "foreign-stop"

    def run(self) -> None:
        raise StoppedError("another service's")


class TestOutcomes:
    def test_a_run_that_returns_is_done_with_its_result(self, services, lg):
        """result() returns what run() returned; the state is DONE."""
        handle = services.spawn(Probe(lg, "a", value=42))
        assert handle.result(DUE) == 42
        assert handle.state == State.DONE

    def test_a_run_that_raises_fails(self, services, lg):
        """result() raises what run() raised; the state is FAILED."""
        handle = services.spawn(Probe(lg, "a", value=ValueError("boom")))
        with pytest.raises(ValueError, match="boom"):
            handle.result(DUE)
        assert handle.state == State.FAILED

    def test_a_failed_setup_fails_the_start(self, services, lg):
        """healthy() raises a SetupError naming the service; it never runs."""
        handle = services.spawn(Probe(lg, "a", setup_error=OSError("no disk")))
        with pytest.raises(SetupError, match="a: setup failed: no disk"):
            handle.healthy(DUE)
        assert handle.state == State.FAILED

    def test_a_stop_stops_it(self, services, lg):
        """stop() returns once it has left STOPPED; result() raises StoppedError."""
        handle = services.spawn(Probe(lg, "a", park=True))
        handle.healthy(DUE)
        handle.stop(DUE)
        assert handle.state == State.STOPPED
        with pytest.raises(StoppedError):
            handle.result(0)

    def test_a_run_raising_as_it_is_stopped_fails(self, services, lg):
        """Its error is not taken for the stop: result() raises it."""
        handle = services.spawn(Probe(lg, "a", park=True, value=OSError("closed")))
        handle.healthy(DUE)
        handle.stop(DUE)
        assert handle.state == State.FAILED
        with pytest.raises(OSError, match="closed"):
            handle.result(0)

    def test_a_name_in_use_is_refused(self, services, lg):
        """A second service with a live one's name raises ValueError."""
        services.spawn(Probe(lg, "a", park=True))
        with pytest.raises(ValueError, match="running already"):
            services.spawn(Probe(lg, "a"))

    def test_a_healthy_wait_run_out_as_the_service_came_up_returns_its_state(
        self, services, lg
    ):
        """The wait ran out, and the manager finds the service up by then."""
        handle = services.spawn(Probe(lg, "a", park=True))
        handle.healthy(DUE)
        handle._facts = late_once(handle._facts, "healthy")
        assert handle.healthy(0) == State.RUNNING
        handle._facts = late_once(handle._facts, "healthy")
        assert asyncio.run(handle.ahealthy(0)) == State.RUNNING

    def test_an_awaited_healthy_wait_says_why_it_ran_out(self, services, lg):
        handle = services.spawn(Probe(lg, "a", park=True, deps=("db",)))
        with pytest.raises(DependencyNotRunningError):
            asyncio.run(handle.ahealthy(0))
        with pytest.raises(DependencyNotRunningError):
            asyncio.run(handle.ahealthy(0.001))  # never up: the outcome is not timed

    def test_a_result_wait_on_a_running_service_times_out(self, services, lg):
        handle = services.spawn(Probe(lg, "a", park=True))
        with pytest.raises(TimeoutError, match="'a' has not ended"):
            handle.result(0)

    def test_a_failure_that_tests_false_is_raised(self, services, lg):
        """result() raises it all the same, its truth being no outcome."""
        handle = services.spawn(Probe(lg, "a", value=FalsyError("empty")))
        with pytest.raises(FalsyError):
            handle.result(DUE)

    def test_a_failure_that_does_not_print_fails_its_service_alone(self, services, lg):
        """result() raises it, and the manager goes on."""
        handle = services.spawn(Probe(lg, "a", value=UnprintableError()))
        with pytest.raises(UnprintableError):
            handle.result(DUE)
        assert services.spawn(Probe(lg, "b", value=42)).result(DUE) == 42

    def test_a_run_raising_a_stop_it_was_not_given_fails(self, services, lg):
        """A StoppedError from a run nothing stopped is a failure, not a stop."""
        handle = services.spawn(RaisesForeignStop(lg))
        with pytest.raises(RunError, match="foreign-stop"):
            handle.result(DUE)
        assert handle.state == State.FAILED

    def test_reading_a_failure_again_does_not_grow_its_traceback(self, services, lg):
        """Each result() raises the error as it was, not with every earlier raise."""
        handle = services.spawn(Probe(lg, "a", value=ValueError("boom")))
        depths = []
        for _ in range(3):
            try:
                handle.result(DUE)
            except ValueError as e:
                depths.append(len(traceback.extract_tb(e.__traceback__)))
        assert len(depths) == 3 and depths[0] == depths[1] == depths[2], depths

    def test_the_result_outlives_close(self, services, lg):
        """The outcome of a service that has left is read after close()."""
        done = services.spawn(Probe(lg, "a", value=42))
        failed = services.spawn(Probe(lg, "b", value=ValueError("boom")))
        assert done.result(DUE) == 42
        with pytest.raises(ValueError):
            failed.result(DUE)
        services.close()
        assert done.result(DUE) == 42
        with pytest.raises(ValueError, match="boom"):
            failed.result(DUE)
        done.stop(DUE)  # it has left: nothing to stop

    def test_a_failed_teardown_leaves_the_runs_outcome(self, services, lg):
        """What run() returned or raised stands; the teardown's error does not."""
        torn = OSError("no disk")
        done = services.spawn(Probe(lg, "a", value=42, teardown_error=torn))
        assert done.result(DUE) == 42
        assert done.state == State.DONE
        boom = ValueError("boom")
        failed = services.spawn(Probe(lg, "b", value=boom, teardown_error=torn))
        with pytest.raises(ValueError, match="boom"):
            failed.result(DUE)


class TestRefusals:
    def test_a_handle_is_not_made_by_hand(self):
        """It comes from spawn(): TypeError, and no public name makes one."""
        with pytest.raises(TypeError, match="comes from spawn"):
            Handle()
        assert not hasattr(Handle, "of")

    def test_healthy_without_a_timeout_waits_until_each_is_up(self, services, lg):
        """As Handle.healthy() does: no bound unless one is given."""
        a = services.spawn(Probe(lg, "a", park=True))
        b = services.spawn(Probe(lg, "b", park=True, deps=("a",)))
        services.healthy(a, b)
        assert (a.state, b.state) == (State.RUNNING, State.RUNNING)

    def test_what_is_not_a_service_is_refused(self, services, lg):
        """TypeError, and the services go on."""
        with pytest.raises(TypeError, match="not a Service"):
            within_due(lambda: services.spawn(object()))  # type: ignore[arg-type]
        assert (
            within_due(lambda: services.spawn(Probe(lg, "a", value=1)).result(DUE)) == 1
        )

    def test_a_service_the_manager_cannot_read_fails_its_spawn_alone(
        self, services, lg
    ):
        """Its error reaches the caller, and the services go on."""
        with pytest.raises(RuntimeError, match="no name"):
            within_due(lambda: services.spawn(Nameless(lg)))
        assert (
            within_due(lambda: services.spawn(Probe(lg, "a", value=1)).result(DUE)) == 1
        )

    @pytest.mark.parametrize("kind", [ScheduledAsync, ScheduledOwnRun])
    def test_a_scheduled_service_that_is_not_one_is_refused(self, services, lg, kind):
        """Async, or with a run() of its own: its tick loop would not run."""
        with pytest.raises(TypeError, match="ScheduledService"):
            services.spawn(kind(lg))

    def test_an_uninterrupted_run_is_refused(self, services, lg):
        """A service's stop cancels its run, which the mark would deny."""
        with pytest.raises(TypeError, match="@uninterrupted"):
            services.spawn(UninterruptedRun(lg))

    @pytest.mark.parametrize("step", ["setup", "teardown"])
    def test_a_plain_function_as_an_async_services_step_is_refused(self, lg, step):
        """It would block the loop, and what it returned could not be awaited."""
        kind = type("PlainStep", (AsyncProbe,), {step: lambda self: None})
        with (
            Runtime(lg) as rt,
            Services(lg, rt, on=rt, stop_timeout=DUE) as services,
            pytest.raises(TypeError, match=rf"{step}\(\) is a coroutine"),
        ):
            services.spawn(kind(lg, "a", deps=("never-spawned",)))

    @pytest.mark.parametrize("call", ["stop", "healthy", "result"])
    def test_a_negative_timeout_is_refused(self, services, lg, call):
        """ValueError before the manager is asked: the service runs on."""
        handle = services.spawn(Probe(lg, "a", park=True))
        handle.healthy(DUE)
        with pytest.raises(ValueError, match="negative"):
            getattr(handle, call)(-1.0)
        with pytest.raises(ValueError, match="negative"):
            services.healthy(handle, timeout=-1.0)
        assert handle.state == State.RUNNING

    @pytest.mark.parametrize(
        ("call", "awaited"),
        [
            (lambda services, handle: services.spawn(None), "aspawn"),
            (lambda services, handle: services.close(), "aclose"),
            (lambda services, handle: handle.stop(), "astop"),
            (lambda services, handle: handle.healthy(0), "ahealthy"),
            (lambda services, handle: handle.state, "astate"),
        ],
        ids=["spawn", "close", "stop", "healthy", "state"],
    )
    def test_a_blocking_call_on_a_loop_is_told_what_to_await(self, lg, call, awaited):
        with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
            # Not up: healthy() asks why. Not home, as a child's: state asks too
            spawned = services.spawn(Probe(lg, "a", deps=("none",)))
            handle = Handle._of(spawned._inbox, spawned._facts, None, home=False)

            async def on_a_loop() -> None:
                call(services, handle)

            with pytest.raises(RuntimeError, match=rf"await {awaited}\(\)"):
                asyncio.run(on_a_loop())

    def test_a_negative_stop_timeout_is_refused(self, lg):
        with Runtime(lg) as rt, pytest.raises(ValueError, match="negative"):
            # Closed at once if made: a failing refusal leaves nothing behind
            Services(lg, rt, on=rt, stop_timeout=-1.0).close()


class TestDependencies:
    def test_a_service_waits_for_its_dependencies(self, services, lg):
        """Spawned before its dependency, it starts once the dependency runs."""
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        with pytest.raises(DependencyNotRunningError, match="'db'"):
            api.healthy(0)
        assert api.state == State.CREATED
        services.spawn(Probe(lg, "db", park=True))
        assert api.healthy(DUE) == State.RUNNING

    def test_shutdown_stops_dependents_first(self, services, lg):
        """Whatever the order they were spawned in."""
        torn: Chan[str] = Chan(None)
        handles = [
            services.spawn(Probe(lg, "api", park=True, deps=("db",), torn=torn)),
            services.spawn(Probe(lg, "web", park=True, deps=("api",), torn=torn)),
            services.spawn(Probe(lg, "db", park=True, torn=torn)),
        ]
        services.healthy(*handles, timeout=DUE)
        services.close()
        assert drain(torn, 3) == ["web", "api", "db"]

    def test_shutdown_stops_independent_services_at_the_same_time(self, services, lg):
        """One held in its teardown holds up its own dependency, and nothing
        else: the other two stop in their own order."""
        torn: Chan[str] = Chan(None)
        release: Chan[Any] = Chan(1)
        api = Probe(lg, "api", park=True, deps=("db",), torn=torn, torn_waits=release)
        handles = [
            services.spawn(Probe(lg, "db", park=True, torn=torn)),
            services.spawn(Probe(lg, "cache", park=True, torn=torn)),
            services.spawn(Probe(lg, "web", park=True, deps=("cache",), torn=torn)),
        ]
        services.healthy(*handles, timeout=DUE)
        services.spawn(api).healthy(DUE)
        closing = threading.Thread(target=services.close)
        closing.start()
        try:
            assert sorted(drain(torn, 3)) == ["api", "cache", "web"]
            with pytest.raises(TimeoutError):
                torn.recv(timeout=0)
        finally:
            release.send(None)
            closing.join(DUE)
        assert drain(torn, 1) == ["db"]

    def test_a_cycle_is_refused(self, services, lg):
        """A service whose dependencies lead back to it raises CycleError."""
        services.spawn(Probe(lg, "a", park=True, deps=("b",)))
        with pytest.raises(CycleError, match="b → a → b"):
            services.spawn(Probe(lg, "b", park=True, deps=("a",)))

    def test_dependencies_changed_after_the_spawn_make_no_cycle(self, services, lg):
        """What a service depends on is read as it is taken in."""
        a = Probe(lg, "a", park=True)
        services.spawn(a).healthy(DUE)
        a._deps = ("b",)
        b = services.spawn(Probe(lg, "b", park=True, deps=("a",)))
        assert b.healthy(DUE) == State.RUNNING

    def test_a_stop_before_its_start_ends_it_at_once(self, services, lg):
        """A service still waiting leaves STOPPED, its healthy() raising RunError."""
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        api.stop(DUE)
        assert api.state == State.STOPPED
        with pytest.raises(RunError, match="stopped during startup"):
            api.healthy(0)


class TestHealth:
    def test_health_given_with_a_scheduler_is_refused(self, lg):
        """Its workers' monitors are set by their hooks: ValueError."""
        health = HealthConfig(interval=5.0)
        with Runtime(lg) as rt:
            sched = Scheduler(rt, hooks=WorkerHooks())
            with pytest.raises(ValueError, match="WorkerHooks"):
                Services(lg, rt, on=sched, stop_timeout=DUE, health=health)

    def test_a_stop_overtakes_a_service_not_yet_healthy(self, services, lg):
        """healthy() raises: stopped during startup; health later is not heard."""
        gate: Chan[Any] = Chan(None)
        handle = services.spawn(Gated(lg, "a", gate))
        handle.stop(DUE)
        with pytest.raises(RunError, match="stopped during startup"):
            handle.healthy(0)
        gate.send(True)
        assert handle.state == State.STOPPED

    def test_a_run_returning_before_it_is_healthy_is_done(self, services, lg):
        """healthy() returns DONE: it will not come up, nor did it fail."""
        handle = services.spawn(Gated(lg, "a", Chan(None), returns=True, value=7))
        assert handle.healthy(DUE) == State.DONE
        assert handle.result(DUE) == 7

    def test_running_waits_for_the_health_check(self, services, lg):
        """STARTING until is_healthy() holds; RUNNING then."""
        gate: Chan[Any] = Chan(None)
        handle = services.spawn(Gated(lg, "a", gate))
        assert wait_until(lambda: handle.state == State.STARTING, DUE)  # it began
        with pytest.raises(HealthTimeoutError):
            handle.healthy(0)
        gate.send(True)
        assert handle.healthy(DUE) == State.RUNNING

    def test_a_health_check_that_raises_fails_the_service(self, services, lg):
        """The service is stopped and leaves FAILED; healthy() names the cause."""
        handle = services.spawn(Sick(lg, "a", Chan(None)))
        with pytest.raises(RunError, match="probe down"):
            handle.healthy(DUE)
        with pytest.raises(RunError, match="probe down"):
            handle.result(DUE)
        assert handle.state == State.FAILED

    def test_a_dependent_waits_for_its_dependencys_health(self, services, lg):
        """A dependency STARTING does not release its dependent."""
        gate: Chan[Any] = Chan(None)
        services.spawn(Gated(lg, "db", gate))
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        with pytest.raises(DependencyNotRunningError):
            api.healthy(0)
        gate.send(True)
        assert api.healthy(DUE) == State.RUNNING

    def test_a_scheduler_without_the_hooks_fails_a_health_check(self, lg):
        """Its workers have no monitor: a service with a health check fails,
        naming the hooks; one without runs."""
        with Runtime(lg) as rt:
            on = Scheduler(rt)
            with Services(lg, rt, on=on, stop_timeout=DUE) as services:
                handle = services.spawn(Gated(lg, "a", Chan(None)))
                with pytest.raises(RunError, match="WorkerHooks"):
                    handle.healthy(DUE)
                assert services.spawn(Probe(lg, "b", value=1)).result(DUE) == 1


class TestClosing:
    def test_after_close_a_spawn_is_refused(self, lg):
        """spawn() raises NotRunningError once closed."""
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            services.close()
            with pytest.raises(NotRunningError):
                services.spawn(Probe(lg, "a"))

    def test_close_in_a_coroutine_is_refused_before_anything_changes(
        self, lg, monkeypatch
    ):
        """Its stop at exit stays registered, and the services run on."""
        with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
            unregistered: list[Any] = []
            monkeypatch.setattr(atexit, "unregister", unregistered.append)

            async def close() -> None:
                services.close()

            with pytest.raises(RuntimeError, match="event loop"):
                asyncio.run(close())
            assert unregistered == []
            monkeypatch.undo()
            assert services.spawn(Probe(lg, "a", value=42)).result(DUE) == 42

    def test_a_second_close_waits_for_the_one_under_way(self, lg, monkeypatch):
        """Both return, once the services have stopped."""
        asked: Chan[Any] = Chan(None)
        shutdown = Manager.shutdown

        def counted(*args: Any) -> None:
            shutdown(*args)
            asked.send(None, timeout=0)

        monkeypatch.setattr(Manager, "shutdown", counted)
        release: Chan[Any] = Chan(1)
        outcome: list[Any] = []
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            held = services.spawn(Probe(lg, "a", park=True, torn_waits=release))
            held.healthy(DUE)
            closes = [
                threading.Thread(target=_record_close, args=(services, outcome))
                for _ in range(2)
            ]
            try:
                for close in closes:
                    close.start()
                    asked.recv(DUE)
                assert outcome == []  # both wait for the service
            finally:
                release.send(None)
            for close in closes:
                close.join(DUE)
        assert outcome == [None, None]
        assert held.state == State.STOPPED

    def test_a_close_under_way_returns_when_the_manager_is_stopped(self, lg):
        """The manager's task stopped while a close() waits on a service held
        in its teardown: the close() returns, and the service's waits end."""
        torn: Chan[str] = Chan(None)
        release: Chan[Any] = Chan(1)
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            held = services.spawn(
                Probe(lg, "a", park=True, torn=torn, torn_waits=release)
            )
            held.healthy(DUE)
            outcome: list[Any] = []
            closing = threading.Thread(target=_record_close, args=(services, outcome))
            closing.start()
            try:
                assert torn.recv(DUE) == "a"  # in its teardown: the close waits
                services._task.cancel()
                closing.join(DUE)
                assert not closing.is_alive()
                with pytest.raises(NotRunningError):
                    held.result(DUE)
            finally:
                release.send(None)

    def test_a_runtime_shutdown_first_leaves_no_caller_waiting(self, lg):
        """The runtime stopping the manager answers its open requests."""
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
            outcome: list[BaseException] = []
            waiter = threading.Thread(target=_record_result, args=(api, outcome))
            waiter.start()
            rt.shutdown(DUE)
            waiter.join(DUE)
            assert not waiter.is_alive()
            assert isinstance(outcome[0], NotRunningError)
            services.close()  # closed already: returns

    def test_a_runtime_shutdown_during_close_ends_it(self, lg, caplog):
        """The manager ends with the runtime, and nothing of the close is left
        behind for the event loop to complain about."""
        torn: Chan[str] = Chan(None)
        release: Chan[Any] = Chan(1)
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            held = Probe(lg, "a", park=True, torn=torn, torn_waits=release)
            services.spawn(held).healthy(DUE)
            closing = threading.Thread(target=services.close, daemon=True)
            closing.start()
            torn.recv(DUE)
            rt.shutdown(0)
            closing.join(DUE)
            release.send(None)
            assert not closing.is_alive()
        gc.collect()  # a task dropped with its error unread complains here
        assert [r for r in caplog.records if r.name == "asyncio"] == []

    def test_state_and_result_agree_once_the_runtime_stopped_first(self, lg):
        """The manager ended with the service running: neither knows its end."""
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            handle = services.spawn(Probe(lg, "a", park=True))
            handle.healthy(DUE)
        for read in (lambda: handle.state, lambda: handle.result(0)):
            with pytest.raises(NotRunningError):
                read()
        for aread in (handle.astate, lambda: handle.aresult(0)):
            with pytest.raises(NotRunningError):
                asyncio.run(aread())
        services.close()

    def test_close_returns_when_the_stops_fail(self, lg, monkeypatch):
        """The manager fails with what broke them, and nothing waits on it."""

        def broken(_: Registry) -> Any:
            raise RuntimeError("no order")

        monkeypatch.setattr(Registry, "stop_order", broken)
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            handle = services.spawn(Probe(lg, "a", park=True))
            handle.healthy(DUE)
            within_due(services.close)
            with pytest.raises(NotRunningError):
                handle.result(DUE)

    def test_a_manager_that_never_ran_leaves_no_caller_waiting(self, lg):
        """The runtime stopped before the manager's first step: a request sent
        before that is refused, as are later ones, and close() returns."""
        made: list[Services] = []
        held, built = threading.Event(), threading.Event()
        waited: list[bool] = []
        refused: list[BaseException] = []

        async def hold_the_loop() -> None:
            held.set()
            # The manager's launch waits behind this step, until it is stopped
            waited.append(built.wait(DUE))
            waited.append(wait_until(made[0]._task._t.token.is_set, DUE))

        def ask() -> None:
            try:
                made[0].spawn(Probe(lg, "early"))
            except BaseException as e:
                refused.append(e)

        early = threading.Thread(target=ask, daemon=True)
        with Runtime(lg) as rt:
            rt.spawn(hold_the_loop)
            assert held.wait(DUE)
            made.append(Services(lg, rt, on=rt, stop_timeout=DUE))
            early.start()
            assert wait_until(lambda: len(made[0]._inbox) == 1, DUE)
            built.set()
        assert waited == [True, True]  # the loop was held until the stop
        early.join(DUE)
        assert [type(e) for e in refused] == [NotRunningError]
        with pytest.raises(NotRunningError):
            within_due(lambda: made[0].spawn(Probe(lg, "late")))
        within_due(made[0].close)


def _spawned(services: Services, service: Service, into: list[Any]) -> bool:
    """Spawn *service* into *into*; False while it is refused as still running."""
    try:
        into.append(services.spawn(service))
    except ValueError:
        return False
    return True


class FalsyError(Exception):
    """An error whose truth value is False."""

    def __bool__(self) -> bool:
        return False


class UnprintableError(Exception):
    """An error whose message cannot be read."""

    def __str__(self) -> str:
        raise ValueError("no message")


class LateOnce:
    """A promise whose first timed read runs out, though it is settled."""

    def __init__(self, promise: Any) -> None:
        self._promise, self._late = promise, True

    def wait(self, timeout: float | None = None) -> Any:
        if self._late:
            self._late = False
            raise TimeoutError
        return self._promise.wait(timeout)

    def __await__(self) -> Any:
        return self._promise.__await__()

    def is_settled(self) -> bool:
        return bool(self._promise.is_settled())


def late_once(facts: Any, fact: str) -> Any:
    """*facts*, the first timed read of *fact* running out."""
    return facts._replace(**{fact: LateOnce(getattr(facts, fact))})


def _record_close(services: Any, outcome: list[Any]) -> None:
    """Call services.close(), keeping what it raises, or None."""
    try:
        services.close()
    except BaseException as e:
        outcome.append(e)
    else:
        outcome.append(None)


def _record_result(handle: Any, outcome: list[BaseException]) -> None:
    """Call handle.result(), keeping what it raises."""
    try:
        handle.result(DUE)
    except BaseException as e:
        outcome.append(e)


class AsyncDeaf(AsyncService):
    """Its run stops itself, swallows the cancel that brings, says so on
    *deaf* and goes on: a stop() then cancels nothing, and only a kill ends it."""

    def __init__(self, lg: Logger, name: str, deaf: Chan[Any]) -> None:
        self._lg, self._name, self._deaf = lg, name, deaf

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        this_task().token.stop()  # the task's one cancel, taken here
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        # In an empty context, off the stopped token, which ends a Chan wait
        asyncio.get_running_loop().create_task(
            self._deaf.asend(None), context=contextvars.Context()
        )
        await asyncio.Event().wait()


class StopsItsDeafKid(AsyncService):
    """Spawns *kid*, an AsyncDeaf, stops it with no time to comply once it is
    deaf, and sends on *seen* what the stop raised and how the kid then ended."""

    def __init__(
        self, lg: Logger, kid: AsyncDeaf, deaf: Chan[Any], seen: Chan[str]
    ) -> None:
        self._lg, self._kid, self._deaf, self._seen = lg, kid, deaf, seen

    @property
    def name(self) -> str:
        return "parent"

    async def run(self) -> None:
        child = await self.aspawn(self._kid)
        await self._deaf.arecv(DUE)
        try:
            await child.astop(0)
        except TimeoutError:
            await self._seen.asend("stop timed out")
        try:
            await child.aresult(DUE)
        except StoppedError:
            await self._seen.asend("kid stopped")
        except TimeoutError:
            await self._seen.asend("kid still runs")
        await asyncio.Event().wait()


class ReadsState(AsyncService):
    """Returns the state *handle* gives."""

    def __init__(self, lg: Logger, handle: Handle) -> None:
        self._lg, self._handle = lg, handle

    @property
    def name(self) -> str:
        return "reads-state"

    async def run(self) -> State:
        return await self._handle.astate()


class TestAwaited:
    def test_a_handle_given_to_a_service_gives_the_state(self, services, lg):
        """In a worker too, where its facts are proxies, unreadable on a loop."""
        parked = services.spawn(AsyncProbe(lg, "a", park=True))
        parked.healthy(DUE)
        reads = services.spawn(ReadsState(lg, parked))
        assert reads.result(DUE) == State.RUNNING

    def test_services_are_run_from_a_coroutine(self, lg):
        """aspawn(), ahealthy() and ``async with``, as their blocking forms."""

        async def main(rt: Runtime) -> Any:
            async with Services(lg, rt, on=rt, stop_timeout=DUE) as services:
                done = await services.aspawn(Probe(lg, "a", value=42))
                parked = await services.aspawn(Probe(lg, "b", park=True))
                await services.ahealthy(parked, timeout=DUE)
                assert await done.aresult(DUE) == 42
                assert await parked.astate() == State.RUNNING
            return parked

        with Runtime(lg) as rt:
            parked = asyncio.run(main(rt))
        assert parked.state == State.STOPPED

    def test_an_async_block_left_by_an_error_raises_that_error(self, lg):
        """As the blocking ``with``: the block's error, the services closed."""

        async def main(rt: Runtime) -> None:
            async with Services(lg, rt, on=rt, stop_timeout=DUE) as services:
                await services.aspawn(Probe(lg, "a", park=True))
                raise ValueError("boom")

        with Runtime(lg) as rt, pytest.raises(ValueError, match="boom"):
            asyncio.run(main(rt))


class TestOverdueStop:
    def test_a_thread_that_ignores_its_stop_is_lost(self, services, lg):
        """stop() raises TimeoutError at its timeout; the service has left ABANDONED,
        and result() says so."""
        release: Chan[Any] = Chan(1)
        handle = services.spawn(Deaf(lg, "a", release))
        try:
            handle.healthy(DUE)
            with pytest.raises(TimeoutError, match="'a' did not stop"):
                handle.stop(0)
            assert handle.state == State.ABANDONED
            with pytest.raises(RunError, match="abandoned: still running"):
                handle.result(0)
        finally:
            release.send(None)

    def test_a_stop_run_out_as_the_service_left_returns(self, services, lg):
        """The wait ran out, and the manager finds the service gone by then."""
        handle = services.spawn(Probe(lg, "a", park=True))
        handle.healthy(DUE)
        handle.stop(DUE)
        handle._facts = late_once(handle._facts, "over")
        handle.stop(0)
        handle._facts = late_once(handle._facts, "over")
        asyncio.run(handle.astop(0))
        assert handle.state == State.STOPPED

    def test_a_lost_service_is_not_spawned_again_while_it_runs(self, services, lg):
        """Two runs of one object would share its token and its state."""
        release: Chan[Any] = Chan(1)
        deaf = Deaf(lg, "a", release)
        handle = services.spawn(deaf)
        try:
            handle.healthy(DUE)
            with pytest.raises(TimeoutError):
                handle.stop(0)
            with pytest.raises(ValueError, match="'a' still runs"):
                services.spawn(deaf)
        finally:
            release.send(None)

    def test_a_lost_service_runs_again_once_its_thread_ended(self, lg):
        """On the runtime, whose task tells when the lost thread has ended."""
        release: Chan[Any] = Chan(1)
        deaf = Deaf(lg, "a", release)
        with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as svcs:
            handle = svcs.spawn(deaf)
            handle.healthy(DUE)
            with pytest.raises(TimeoutError):
                handle.stop(0)
            release.send(None)
            # Nothing signals the lost thread's end: spawn until it is taken
            again = []
            assert wait_until(lambda: _spawned(svcs, deaf, again), DUE)
            release.send(None)
            assert again[0].result(DUE) is None

    def test_an_async_run_that_ignores_its_stop_is_killed(self, services, lg):
        """stop() raises TimeoutError at its timeout and kills the task: it
        leaves STOPPED once the kill has ended it."""
        deaf: Chan[Any] = Chan(1)
        handle = services.spawn(AsyncDeaf(lg, "a", deaf))
        deaf.recv(DUE)
        with pytest.raises(TimeoutError, match="'a' did not stop"):
            handle.stop(0)
        with pytest.raises(StoppedError):
            handle.result(DUE)
        assert handle.state == State.STOPPED

    def test_an_async_service_held_in_its_teardown_leaves_at_the_timeout(
        self, services, lg
    ):
        """The service is STOPPED, and nothing waits for the kill to end it."""
        release: Chan[Any] = Chan(1)
        handle = services.spawn(AsyncProbe(lg, "a", park=True, torn_waits=release))
        handle.healthy(DUE)
        try:
            with pytest.raises(TimeoutError, match="'a' did not stop"):
                handle.stop(0)
            assert handle.state == State.STOPPED
            with pytest.raises(StoppedError):
                handle.result(0)
        finally:
            release.send(None)

    def test_a_given_up_parent_takes_its_children_with_it(self, lg):
        """Nothing of its tree is left open past the timeout. On the runtime,
        where the child's handle can be handed out."""
        release: Chan[Any] = Chan(2)
        kids: Chan[Any] = Chan(1, process=False)
        kid = AsyncProbe(lg, "kid", park=True, torn_waits=release)
        with Runtime(lg) as rt, Services(lg, rt, on=rt, stop_timeout=DUE) as services:
            parent = services.spawn(Deaf(lg, "p", release, kid, kids))
            child = kids.recv(DUE)
            try:
                with pytest.raises(TimeoutError):
                    parent.stop(0)
                assert parent.state == State.ABANDONED
                with pytest.raises(StoppedError):
                    child.result(0)
            finally:
                release.send(None)
                release.send(None)

    def test_an_async_child_that_ignores_its_stop_is_killed(self, services, lg):
        """As a service of Services is: the child's handle kills its task."""
        deaf: Chan[Any] = Chan(1)
        seen: Chan[str] = Chan(2)
        services.spawn(StopsItsDeafKid(lg, AsyncDeaf(lg, "kid", deaf), deaf, seen))
        assert [seen.recv(DUE), seen.recv(DUE)] == ["stop timed out", "kid stopped"]

    def test_a_shutdown_kills_an_async_run_that_ignores_its_stop(self, lg):
        """close() returns, not waiting for the kill to end it."""
        deaf: Chan[Any] = Chan(1)
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=0)
            handle = services.spawn(AsyncDeaf(lg, "a", deaf))
            deaf.recv(DUE)
            within_due(services.close)
            with pytest.raises((StoppedError, NotRunningError)):
                handle.result(DUE)

    @pytest.mark.parametrize("on", ["runtime", "scheduler"])
    def test_a_shutdown_goes_on_past_a_lost_service(self, lg, on):
        """close() gives up on a thread deaf to its stop at the stop timeout."""
        release: Chan[Any] = Chan(1)
        with Runtime(lg) as rt:
            spawner = rt if on == "runtime" else Scheduler(rt)
            try:
                with Services(lg, rt, on=spawner, stop_timeout=0) as services:
                    handle = services.spawn(Deaf(lg, "a", release))
                    handle.healthy(DUE)
                assert handle.state == State.ABANDONED
            finally:
                release.send(None)
