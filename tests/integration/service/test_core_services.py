# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: services as tasks on a spawner, managed by one task.

Each test runs with the services on the runtime itself, and on a Scheduler,
which places them in worker processes. Probes are module level, so they pickle,
and report over process Chans."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
import traceback
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, NotRunningError, Runtime, Scheduler, StoppedError
from appinfra.service import (
    AsyncService,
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
from appinfra.service.state import State
from tests.helpers.lg import quiet_lg

# Seconds a wait expected to end now may take, a worker's start included
DUE = 30.0


class Probe(Service):
    """Returns *value*, raises it if an exception, or parks until stopped."""

    def __init__(
        self,
        lg: Logger,
        name: str,
        *,
        value: Any = None,
        park: bool = False,
        deps: tuple[str, ...] = (),
        torn: Chan[str] | None = None,
        setup_error: Exception | None = None,
    ) -> None:
        self._lg, self._name, self._value, self._park = lg, name, value, park
        self._deps, self._torn, self._setup_error = deps, torn, setup_error

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return list(self._deps)

    def setup(self) -> None:
        if self._setup_error is not None:
            raise self._setup_error

    def run(self) -> Any:
        if self._park:
            self.stopping.wait()
            return None
        if isinstance(self._value, Exception):
            raise self._value
        return self._value

    def teardown(self) -> None:
        if self._torn is not None:
            self._torn.send(self._name)


class AsyncParked(AsyncService):
    """Parks on the loop until cancelled; reports its teardown."""

    def __init__(self, lg: Logger, name: str, torn: Chan[str]) -> None:
        self._lg, self._name, self._torn = lg, name, torn

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        await asyncio.Event().wait()

    def teardown(self) -> None:
        self._torn.send(self._name)


class Gated(Service):
    """Healthy once *gate* has had a value; parks until stopped."""

    def __init__(self, lg: Logger, name: str, gate: Chan[Any]) -> None:
        self._lg, self._name, self._gate, self._open = lg, name, gate, False

    @property
    def name(self) -> str:
        return self._name

    def is_healthy(self) -> bool:
        if not self._open:
            try:
                self._gate.recv(timeout=0)
                self._open = True
            except TimeoutError:
                pass
        return self._open

    def run(self) -> None:
        self.stopping.wait()


class Sick(Gated):
    """Its health check raises."""

    def is_healthy(self) -> bool:
        raise RuntimeError("probe down")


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


@pytest.fixture
def lg() -> Logger:
    """A real logger, which a worker process can carry."""
    return quiet_lg()


@pytest.fixture(params=["runtime", "scheduler"])
def services(request: pytest.FixtureRequest, lg: Logger) -> Iterator[Services]:
    """Services on the runtime itself, or on a Scheduler's workers."""
    with Runtime(lg) as rt:
        on = rt if request.param == "runtime" else Scheduler(rt, hooks=WorkerHooks())
        with Services(lg, rt, on=on, stop_timeout=DUE) as services:
            yield services


def within_due(fn: Callable[[], Any]) -> Any:
    """fn(), on a thread: a call still blocked after DUE seconds fails the
    test rather than hanging it. The deadline is the failure path."""
    outcome: list[tuple[bool, Any]] = []

    def call() -> None:
        try:
            outcome.append((True, fn()))
        except BaseException as e:
            outcome.append((False, e))

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    caller.join(DUE)
    assert outcome, f"still blocked after {DUE}s"
    returned, value = outcome[0]
    if not returned:
        raise value
    return value


def drain(chan: Chan[str], n: int) -> list[str]:
    """The next *n* values on *chan*."""
    return [chan.recv(DUE) for _ in range(n)]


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
        """ready() raises a SetupError naming the service; it never runs."""
        handle = services.spawn(Probe(lg, "a", setup_error=OSError("no disk")))
        with pytest.raises(SetupError, match="a: setup failed: no disk"):
            handle.ready(DUE)
        assert handle.state == State.FAILED

    def test_a_stop_stops_it(self, services, lg):
        """stop() returns once it has left STOPPED; result() raises StoppedError."""
        handle = services.spawn(Probe(lg, "a", park=True))
        handle.ready(DUE)
        handle.stop(DUE)
        assert handle.state == State.STOPPED
        with pytest.raises(StoppedError):
            handle.result(0)

    def test_a_name_in_use_is_refused(self, services, lg):
        """A second service with a live one's name raises ValueError."""
        services.spawn(Probe(lg, "a", park=True))
        with pytest.raises(ValueError, match="running already"):
            services.spawn(Probe(lg, "a"))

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


class TestRefusals:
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

    @pytest.mark.parametrize("call", ["stop", "ready", "result"])
    def test_a_negative_timeout_is_refused(self, services, lg, call):
        """ValueError before the manager is asked: the service runs on."""
        handle = services.spawn(Probe(lg, "a", park=True))
        handle.ready(DUE)
        with pytest.raises(ValueError, match="negative"):
            getattr(handle, call)(-1.0)
        with pytest.raises(ValueError, match="negative"):
            services.ready(handle, timeout=-1.0)
        assert handle.state == State.RUNNING

    def test_a_negative_stop_timeout_is_refused(self, lg):
        with Runtime(lg) as rt, pytest.raises(ValueError, match="negative"):
            # Closed at once if made: a failing refusal leaves nothing behind
            Services(lg, rt, on=rt, stop_timeout=-1.0).close()


class TestDependencies:
    def test_a_service_waits_for_its_dependencies(self, services, lg):
        """Spawned before its dependency, it starts once the dependency runs."""
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        with pytest.raises(DependencyNotRunningError, match="'db'"):
            api.ready(0)
        assert api.state == State.CREATED
        services.spawn(Probe(lg, "db", park=True))
        assert api.ready(DUE) == State.RUNNING

    def test_shutdown_stops_in_start_order_reversed(self, services, lg):
        """A dependent spawned first started last, so it stops first."""
        torn: Chan[str] = Chan(None)
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",), torn=torn))
        db = services.spawn(Probe(lg, "db", park=True, torn=torn))
        services.ready(api, db, timeout=DUE)
        services.ready(services.spawn(AsyncParked(lg, "tail", torn)), timeout=DUE)
        services.close()
        assert drain(torn, 3) == ["tail", "api", "db"]

    def test_a_cycle_is_refused(self, services, lg):
        """A service whose dependencies lead back to it raises CycleError."""
        services.spawn(Probe(lg, "a", park=True, deps=("b",)))
        with pytest.raises(CycleError, match="b → a → b"):
            services.spawn(Probe(lg, "b", park=True, deps=("a",)))

    def test_a_stop_before_its_start_ends_it_at_once(self, services, lg):
        """A service still waiting leaves STOPPED, its ready() raising RunError."""
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        api.stop(DUE)
        assert api.state == State.STOPPED
        with pytest.raises(RunError, match="stopped during startup"):
            api.ready(0)


class TestHealth:
    def test_running_waits_for_the_health_check(self, services, lg):
        """STARTING until is_healthy() holds; RUNNING then."""
        gate: Chan[Any] = Chan(None)
        handle = services.spawn(Gated(lg, "a", gate))
        with pytest.raises(HealthTimeoutError):
            handle.ready(0)
        gate.send(True)
        assert handle.ready(DUE) == State.RUNNING

    def test_a_health_check_that_raises_fails_the_service(self, services, lg):
        """The service is stopped and leaves FAILED; ready() names the cause."""
        handle = services.spawn(Sick(lg, "a", Chan(None)))
        with pytest.raises(RunError, match="probe down"):
            handle.ready(DUE)
        assert handle.state == State.FAILED

    def test_a_dependent_waits_for_its_dependencys_health(self, services, lg):
        """A dependency STARTING does not release its dependent."""
        gate: Chan[Any] = Chan(None)
        services.spawn(Gated(lg, "db", gate))
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        with pytest.raises(DependencyNotRunningError):
            api.ready(0)
        gate.send(True)
        assert api.ready(DUE) == State.RUNNING

    def test_a_scheduler_without_the_hooks_fails_a_health_check(self, lg):
        """Its workers have no monitor: a service with a health check fails,
        naming the hooks; one without runs."""
        with Runtime(lg) as rt:
            on = Scheduler(rt)
            with Services(lg, rt, on=on, stop_timeout=DUE) as services:
                handle = services.spawn(Gated(lg, "a", Chan(None)))
                with pytest.raises(RunError, match="WorkerHooks"):
                    handle.ready(DUE)
                assert services.spawn(Probe(lg, "b", value=1)).result(DUE) == 1


class TestClosing:
    def test_after_close_a_spawn_is_refused(self, lg):
        """spawn() raises NotRunningError once closed."""
        with Runtime(lg) as rt:
            services = Services(lg, rt, on=rt, stop_timeout=DUE)
            services.close()
            with pytest.raises(NotRunningError):
                services.spawn(Probe(lg, "a"))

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


def _record_result(handle: Any, outcome: list[BaseException]) -> None:
    """Call handle.result(), keeping what it raises."""
    try:
        handle.result(DUE)
    except BaseException as e:
        outcome.append(e)


class Deaf(Service):
    """Its run ignores its stop: it returns once *release* has a value."""

    def __init__(self, lg: Logger, name: str, release: Chan[Any]) -> None:
        self._lg, self._name, self._release = lg, name, release

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        # In an empty context, off the task's token: a stop does not end the wait
        contextvars.Context().run(self._release.recv, DUE)


class AsyncDeaf(AsyncService):
    """Its run stops itself, swallows the cancel that brings, says so on
    *deaf* and goes on: a stop() then cancels nothing, and only a kill ends it."""

    def __init__(self, lg: Logger, name: str, deaf: Chan[Any]) -> None:
        self._lg, self._name, self._deaf = lg, name, deaf

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        self.stopping.stop()  # the run's one cancel, taken here
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        # In an empty context, off the stopped token, which ends a Chan wait
        asyncio.get_running_loop().create_task(
            self._deaf.asend(None), context=contextvars.Context()
        )
        await asyncio.Event().wait()


class TestOverdueStop:
    def test_a_thread_that_ignores_its_stop_is_lost(self, services, lg):
        """stop() raises TimeoutError at its timeout; the service has left LOST,
        and result() says so."""
        release: Chan[Any] = Chan(1)
        handle = services.spawn(Deaf(lg, "a", release))
        try:
            handle.ready(DUE)
            with pytest.raises(TimeoutError, match="'a' did not stop"):
                handle.stop(0)
            assert handle.state == State.LOST
            with pytest.raises(RunError, match="lost: still running"):
                handle.result(0)
        finally:
            release.send(None)

    def test_a_lost_service_is_not_spawned_again_while_it_runs(self, services, lg):
        """Two runs of one object would share its token and its state."""
        release: Chan[Any] = Chan(1)
        deaf = Deaf(lg, "a", release)
        handle = services.spawn(deaf)
        try:
            handle.ready(DUE)
            with pytest.raises(TimeoutError):
                handle.stop(0)
            with pytest.raises(ValueError, match="was lost, and still runs"):
                services.spawn(deaf)
        finally:
            release.send(None)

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

    @pytest.mark.parametrize("on", ["runtime", "scheduler"])
    def test_a_shutdown_goes_on_past_a_lost_service(self, lg, on):
        """close() gives up on a thread deaf to its stop at the stop timeout."""
        release: Chan[Any] = Chan(1)
        with Runtime(lg) as rt:
            spawner = rt if on == "runtime" else Scheduler(rt)
            try:
                with Services(lg, rt, on=spawner, stop_timeout=0) as services:
                    handle = services.spawn(Deaf(lg, "a", release))
                    handle.ready(DUE)
                assert handle.state == State.LOST
            finally:
                release.send(None)
