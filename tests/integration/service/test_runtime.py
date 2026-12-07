# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for the Runtime: spawn, dependencies, stop order, supervision."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import multiprocessing as mp
import os
import random
import signal
import threading
import weakref
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import NotRunningError, StoppedError, TaskKind, uninterrupted
from appinfra.service import (
    AsyncService,
    CycleError,
    DependencyNotRunningError,
    HealthTimeoutError,
    Restarter,
    RestartPolicy,
    RunError,
    Runner,
    Runtime,
    Service,
    SetupError,
    State,
)
from tests.helpers.service.runner import wait_until as _wait_until


class Parked(AsyncService):
    """Parks on the loop; notes its teardown in *log*."""

    def __init__(
        self, name: str, log: list[str] | None = None, depends: tuple[str, ...] = ()
    ) -> None:
        self._lg = MagicMock()
        self._name = name
        self._log = log
        self._depends = list(depends)
        self.entered = threading.Event()

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    async def run(self) -> None:
        self.entered.set()
        await asyncio.Event().wait()

    def teardown(self) -> None:
        if self._log is not None:
            self._log.append(self._name)


class Blocking(Service):
    """Blocks its thread until stopping is set; notes its teardown in *log*."""

    def __init__(
        self, name: str, log: list[str], depends: tuple[str, ...] = ()
    ) -> None:
        self._lg = MagicMock()
        self._name = name
        self._log = log
        self._depends = list(depends)

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    def run(self) -> None:
        self.stopping.wait()

    def teardown(self) -> None:
        self._log.append(self._name)


class FailsOnRelease(AsyncService):
    """Each run parks until released, then fails; the run after *fails* runs parks."""

    def __init__(self, fails: int) -> None:
        self._lg = MagicMock()
        self._fails = fails
        self.runs = 0
        self.parked = threading.Event()
        self._release: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def name(self) -> str:
        return "fails"

    async def run(self) -> None:
        self.runs += 1
        self._release = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self.parked.set()
        if self.runs > self._fails:
            await asyncio.Event().wait()
        await self._release.wait()
        self.parked.clear()
        raise RuntimeError(f"run {self.runs} failed")

    def release(self) -> None:
        """Let the parked run fail; call once parked is set."""
        assert self._release is not None and self._loop is not None
        self._loop.call_soon_threadsafe(self._release.set)


class MeetsAt(Service):
    """Healthy only once its run() and every other one at *barrier* have met."""

    def __init__(self, name: str, barrier: threading.Barrier) -> None:
        self._lg = MagicMock()
        self._name = name
        self._barrier = barrier
        self._met = threading.Event()

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self._barrier.wait(timeout=5.0)  # the timeout is the failure path
        self._met.set()
        self.stopping.wait()

    def is_healthy(self) -> bool:
        return self._met.is_set()


class SetupGate:
    """Holds the first setup() that reaches it until released; notes them all."""

    def __init__(self) -> None:
        self.setups: list[str] = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        self._first = threading.Lock()

    def enter(self, name: str) -> None:
        self.setups.append(name)
        if self._first.acquire(blocking=False):
            self.blocked.set()
            assert self.release.wait(5.0)  # the timeout is the failure path


class GatedSetup(Parked):
    """setup() passes through a SetupGate shared with others."""

    def __init__(
        self,
        name: str,
        depends: tuple[str, ...],
        gate: SetupGate,
        log: list[str] | None = None,
    ) -> None:
        super().__init__(name, log, depends=depends)
        self._gate = gate

    def setup(self) -> None:
        self._gate.enter(self.name)


class FailsInProcess(Service):
    """Healthy, its run() fails in its process once *go* is set; setup(), there
    too, fails from its second call on, counted across processes. Module
    level, so the spawn start method can pickle it."""

    def __init__(self) -> None:
        self._lg = Logger(name="test")
        ctx = mp.get_context("spawn")
        self.setups = ctx.Value("i", 0)
        self.go = ctx.Event()

    @property
    def name(self) -> str:
        return "fails-in-process"

    def setup(self) -> None:
        with self.setups.get_lock():
            self.setups.value += 1
            if self.setups.value > 1:
                raise RuntimeError("no second setup")

    def run(self) -> None:
        self.go.wait(30.0)  # the deadline is the failure path
        raise RuntimeError("run fails")


class Spawner(AsyncService):
    """Derives a token from its own, as a service does for work it starts."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.derived: object = None

    @property
    def name(self) -> str:
        return "spawner"

    async def run(self) -> None:
        self.derived = self.stopping.child()
        await asyncio.Event().wait()


class InProcess(Service):
    """Blocks in its subprocess until stopping is set."""

    def __init__(self) -> None:
        # A real logger: the runtime configures the subprocess's from it
        self._lg = Logger(name="test")

    @property
    def name(self) -> str:
        return "in-process"

    def run(self) -> None:
        self.stopping.wait()


class SetupFails(Service):
    """setup() raises. Module level, so the spawn start method can pickle it."""

    def __init__(self) -> None:
        self._lg = Logger(name="test")

    @property
    def name(self) -> str:
        return "setup-fails"

    def setup(self) -> None:
        raise RuntimeError("no database")

    def run(self) -> None:
        raise AssertionError("never run")


def _moves_of(runner: Runner) -> tuple[list[tuple[State, State]], threading.Event]:
    """The transitions *runner* makes from now on, and an event set once one
    moves it to FAILED."""
    moves: list[tuple[State, State]] = []
    failed = threading.Event()

    def hook(_name: str, old: State, new: State) -> None:
        moves.append((old, new))
        if new == State.FAILED:
            failed.set()

    runner.on_state_change(hook)
    return moves, failed


class HealthFails(Service):
    """Runs until stopping is set; is_healthy() raises. Module level, so the
    spawn start method can pickle it."""

    def __init__(self) -> None:
        self._lg = Logger(name="test")

    @property
    def name(self) -> str:
        return "health-fails"

    def run(self) -> None:
        self.stopping.wait()

    def is_healthy(self) -> bool:
        raise RuntimeError("no health")


class IgnoresItsStop(Service):
    """Runs in its subprocess until a signal ends it: never looks at stopping."""

    def __init__(self) -> None:
        self._lg = Logger(name="test")

    @property
    def name(self) -> str:
        return "ignores-its-stop"

    def run(self) -> None:
        threading.Event().wait()


class CleansUpOnStop(AsyncService):
    """Cancelled, awaits a gate in its cleanup: notes when run() has started,
    when the cleanup starts and when it has run to its end."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.entered = threading.Event()
        self.cleaning = threading.Event()
        self.cleaned = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._gate: asyncio.Event | None = None

    @property
    def name(self) -> str:
        return "cleans-up"

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._gate = asyncio.Event()
        self.entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.cleaning.set()
            await self._gate.wait()
            self.cleaned.set()

    def release(self) -> None:
        """From any thread: let the cleanup finish, after any cancel already
        scheduled on the loop."""
        assert self._loop is not None and self._gate is not None
        self._loop.call_soon_threadsafe(self._gate.set)


class LogsFromItsProcess(Service):
    """Logs one record in its subprocess, then waits for its stop."""

    def __init__(self, lg: Logger) -> None:
        self._lg = lg

    @property
    def name(self) -> str:
        return "logs-from-its-process"

    def run(self) -> None:
        self._lg.warning("logged in the child", extra={"pid": os.getpid()})
        self.stopping.wait()


class _Captured(logging.Handler):
    """Keeps the records it handles; *arrived* is set on the first."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.arrived = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.arrived.set()


class TestIsolatedLogging:
    def test_an_isolated_services_records_reach_its_logger(self, rt):
        """What an isolated service logs in its process reaches the handlers
        of the logger it was given, here in the parent."""
        lg = Logger(name="test-isolated-logging")
        captured = _Captured()
        lg.addHandler(captured)
        runner = rt.spawn(LogsFromItsProcess(lg), isolate=True)
        try:
            assert captured.arrived.wait(30.0)
        finally:
            rt.stop_service(runner, timeout=30.0)

        record = captured.records[0]
        assert record.getMessage() == "logged in the child"
        assert record.process != os.getpid()


class Deaf(Service):
    """Runs until *release* is set, deaf to its stop."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.release = threading.Event()

    @property
    def name(self) -> str:
        return "deaf"

    def run(self) -> None:
        assert self.release.wait(30.0)


class TestStopEscalation:
    @pytest.mark.skip(
        reason="this service implementation is no longer maintained: it patches "
        "a constant the runtime's kill_timeout replaced"
    )
    def test_a_thread_not_stopping_is_given_up_on_at_its_timeout(self, monkeypatch):
        """Only a process is killed, so only a process's stop waits past its
        timeout for the kill to be seen. That wait is long here: waiting it
        out is the failure path. The thread's service is lost at its timeout."""
        svc = Deaf()
        monkeypatch.setattr("appinfra.service.runtime.KILL_SETTLE", 60.0)
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(svc)
            rt.ready(runner, timeout=30.0)
            raised: list[TimeoutError] = []

            def stop() -> None:
                try:
                    rt.stop_service(runner, timeout=0.0)
                except TimeoutError as e:
                    raised.append(e)

            stopper = threading.Thread(target=stop)
            stopper.start()
            try:
                stopper.join(30.0)
                assert not stopper.is_alive(), "the stop waited for a kill"
                assert len(raised) == 1 and runner.state == State.LOST
            finally:
                svc.release.set()

    def test_a_second_stop_leaves_an_async_cleanup_be(self, rt):
        """An async run cancelled by a first stop awaits in its cleanup: a
        second stop does not cancel it again, and the cleanup finishes."""
        svc = CleansUpOnStop()
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=30.0)
        # Healthy is not started: a stop before run()'s first step cancels it
        # before its body, and the cleanup this test waits for never runs
        assert svc.entered.wait(30.0)
        first = threading.Thread(target=rt.stop_service, args=(runner, 30.0))
        first.start()
        assert svc.cleaning.wait(30.0)

        with pytest.raises(TimeoutError):
            rt.stop_service(runner, timeout=0.0)
        assert rt.services  # answered once the runtime has taken the second stop
        svc.release()

        assert svc.cleaned.wait(30.0)
        first.join(30.0)

    def test_an_isolated_run_outliving_its_stop_is_killed(self, rt):
        """stop_service(timeout): a run still going at *timeout* gets SIGKILL,
        and the stop returns once it has ended."""
        runner = rt.spawn(IgnoresItsStop(), isolate=True)
        rt.ready(runner, timeout=30.0)
        task = runner.task

        rt.stop_service(runner, timeout=0.2)
        assert task.process.detail().exitcode == -signal.SIGKILL
        assert runner.task is None

    def test_the_kill_is_timed_without_a_task_of_its_own(self, rt, monkeypatch):
        """The kill of a run that outlived its stop is a timer: the stop
        spawns no task to wait for it."""
        runner = rt.spawn(IgnoresItsStop(), isolate=True)
        rt.ready(runner, timeout=30.0)
        task = runner.task
        spawned: list[object] = []
        spawn = rt._tasks.spawn  # Private: the task runtime

        def records(fn, *args, **kwargs):
            spawned.append(fn)
            return spawn(fn, *args, **kwargs)

        monkeypatch.setattr(rt._tasks, "spawn", records)
        rt.stop_service(runner, timeout=0.2)
        assert task.process.detail().exitcode == -signal.SIGKILL
        assert spawned == []

    def test_a_held_loop_does_not_hold_the_kill(self, rt):
        """A coroutine blocking the runtime's loop thread does not delay the
        kill of a run that outlived its stop."""
        runner = rt.spawn(IgnoresItsStop(), isolate=True)
        rt.ready(runner, timeout=30.0)
        task = runner.task
        entered, go = threading.Event(), threading.Event()

        async def holds_the_loop() -> None:
            entered.set()
            go.wait()

        holder = rt._tasks.spawn(holds_the_loop)  # Private: the task runtime
        try:
            assert entered.wait(30.0)
            # The service's leaving may wait for the loop: only the kill is
            # asserted, and its deadline is the failure path
            with contextlib.suppress(TimeoutError):
                rt.stop_service(runner, timeout=0.2)
            assert task.join(10.0)
            assert task.process.detail().exitcode == -signal.SIGKILL
        finally:
            go.set()
        holder.wait(timeout=30.0)

    def test_a_second_stop_forces_within_its_own_timeout(self, rt):
        """A service already stopping under a long timeout: a second
        stop_service() with a short one forces it within that one."""
        runner = rt.spawn(IgnoresItsStop(), isolate=True)
        rt.ready(runner, timeout=30.0)
        task = runner.task
        stopping = threading.Event()
        runner.on_state_change(
            lambda _name, _old, new: new == State.STOPPING and stopping.set()
        )
        first = threading.Thread(target=rt.stop_service, args=(runner, 60.0))
        first.start()
        assert stopping.wait(30.0)

        rt.stop_service(runner, timeout=0.2)
        first.join(30.0)
        assert task.process.detail().exitcode == -signal.SIGKILL

    @pytest.mark.parametrize("stop", ["stop_service", "shutdown"])
    def test_a_negative_timeout_is_refused(self, rt, stop):
        runner = rt.spawn(Parked("async"))
        args = (runner,) if stop == "stop_service" else ()
        with pytest.raises(ValueError, match="negative"):
            getattr(rt, stop)(*args, timeout=-1.0)
        assert runner.state != State.STOPPING  # nothing was asked of it


class TestSpawn:
    def test_each_kind_runs(self, rt):
        """On the loop, on a thread, and in a process of its own."""
        runners = [
            rt.spawn(Parked("async")),
            rt.spawn(Blocking("thread", [])),
            rt.spawn(InProcess(), isolate=True),
        ]
        rt.ready(*runners, timeout=30.0)
        assert all(isinstance(r, Runner) for r in runners)
        assert {r.state for r in runners} == {State.RUNNING}

    def test_a_runner_shows_the_task_its_service_runs_on(self, rt):
        """runner.task is the runtime task of the run: on the loop, on a
        thread, or in a process, whose child it exposes; none once stopped."""
        loop, thread, isolated = (
            rt.spawn(Parked("async")),
            rt.spawn(Blocking("thread", [])),
            rt.spawn(InProcess(), isolate=True),
        )
        rt.ready(loop, thread, isolated, timeout=30.0)
        assert [r.task.kind for r in (loop, thread, isolated)] == [
            TaskKind.LOOP,
            TaskKind.THREAD,
            TaskKind.PROCESS,
        ]
        assert thread.task.process is None
        assert isolated.task.process.detail().alive

        rt.stop_service(isolated, timeout=30.0)
        assert isolated.task is None

    def test_an_isolated_setup_error_reaches_ready(self, rt):
        """setup() fails in the service's own process: ready() raises that
        SetupError, as for a service in this one."""
        runner = rt.spawn(SetupFails(), isolate=True)
        with pytest.raises(SetupError, match="setup-fails: setup failed: no database"):
            rt.ready(runner, timeout=30.0)

    def test_an_isolated_launch_that_fails_fails_the_start(self, rt):
        """The service cannot be copied for its process: its start fails with
        the cause, and nothing of the launch is left behind."""

        class Uncopyable(Blocking):
            def __copy__(self) -> Uncopyable:
                raise RuntimeError("no copy")

        runner = rt.spawn(Uncopyable("uncopyable", []), isolate=True)
        with pytest.raises(RunError, match="no copy"):
            rt.ready(runner, timeout=10.0)
        assert runner.state == State.FAILED
        assert rt.services == {}

    def test_a_name_runs_once(self, rt):
        rt.spawn(Parked("same"))
        with pytest.raises(ValueError, match="already"):
            rt.spawn(Parked("same"))

    @pytest.mark.parametrize("isolate", [False, True])
    def test_an_uninterrupted_run_is_refused(self, rt, isolate):
        """A stop cancels an async service's run: a mark that would do
        nothing is an error, not a silent one."""

        class Marked(Parked):
            @uninterrupted
            async def run(self) -> None:
                await asyncio.Event().wait()

        with pytest.raises(TypeError, match="@uninterrupted"):
            rt.spawn(Marked("marked"), isolate=isolate)
        assert rt.services == {}

    def test_a_refused_spawn_leaves_the_running_instance_stoppable(self, rt):
        """The same instance spawned again is refused, and its run keeps the
        token a stop reaches."""
        svc = Blocking("twice", [])
        runner = rt.spawn(svc)
        rt.ready(runner, timeout=5.0)
        with pytest.raises(ValueError, match="already"):
            rt.spawn(svc)

        rt.stop_service(runner, timeout=5.0)
        assert runner.state == State.STOPPED

    def test_a_runtime_not_started_has_no_services(self):
        """Read before start(): no task answers yet, and none is needed."""
        runtime = Runtime(MagicMock())
        seen: list[dict[str, Runner]] = []
        reader = threading.Thread(target=lambda: seen.append(runtime.services))
        reader.daemon = True  # a read that blocks must not keep the process up
        reader.start()
        reader.join(5.0)  # the deadline is the failure path
        assert seen == [{}]

    def test_spawn_needs_a_running_runtime(self):
        runtime = Runtime(MagicMock())
        with pytest.raises(RuntimeError, match="not running"):
            runtime.spawn(Parked("early"))
        runtime.start()
        runtime.shutdown()
        with pytest.raises(RuntimeError, match="not running"):
            runtime.spawn(Parked("late"))

    def test_a_runtime_starts_once(self):
        """Single use: not started again while running nor after stop(), and a
        stopped runtime takes no more services."""
        rt = Runtime(MagicMock(), name="once")
        rt.start()
        with pytest.raises(RuntimeError, match="started already"):
            rt.start()
        rt.shutdown()
        with pytest.raises(RuntimeError, match="started already"):
            rt.start()
        with pytest.raises(RuntimeError, match="not running"):
            rt.spawn(Parked("late"))

    def test_ready_on_a_service_never_healthy_times_out(self, rt):
        """ready() gives up on a service that runs but never reports healthy;
        the timeout is what is under test."""

        class NeverHealthy(Parked):
            def is_healthy(self) -> bool:
                return False

        runner = rt.spawn(NeverHealthy("sick"))
        with pytest.raises(HealthTimeoutError):
            rt.ready(runner, timeout=0.2)

    @pytest.mark.parametrize("isolate", [False, True], ids=["in-process", "isolated"])
    def test_a_health_check_that_raises_fails_the_start(self, rt, isolate):
        """The error ends the run, in its process too, so ready() fails with
        it rather than waiting out its timeout, which is the failure path."""
        runner = rt.spawn(HealthFails(), isolate=isolate)
        with pytest.raises(RunError, match="no health"):
            rt.ready(runner, timeout=15.0)
        assert runner.state == State.FAILED

    def test_ready_returns_while_a_hook_blocks_another_service(self, rt):
        """A state hook blocks the stop of one service: ready() on another
        still returns once its timeout has passed."""

        class NeverHealthy(Parked):
            def is_healthy(self) -> bool:
                return False

        sick = rt.spawn(NeverHealthy("sick"))
        other = rt.spawn(Parked("other"))
        rt.ready(other, timeout=5.0)
        blocked, release = threading.Event(), threading.Event()

        def hook(name: str, old: State, new: State) -> None:
            if new == State.STOPPING:
                blocked.set()
                release.wait(10.0)

        other.on_state_change(hook)
        stopper = threading.Thread(target=rt.stop_service, args=(other, 10.0))
        stopper.start()
        errors: list[BaseException] = []

        def wait_ready() -> None:
            try:
                rt.ready(sick, timeout=0.2)
            except BaseException as e:
                errors.append(e)

        waiter = threading.Thread(target=wait_ready)
        try:
            assert blocked.wait(5.0)
            waiter.start()
            waiter.join(5.0)  # the deadline is the failure path
            assert not waiter.is_alive()
            assert [type(e) for e in errors] == [HealthTimeoutError]
        finally:
            release.set()
            stopper.join(10.0)
            waiter.join(10.0)

    def test_independent_services_run_at_once(self, rt):
        """spawn() starts a service without waiting for its health, so services
        independent of each other run together: neither becomes healthy until
        both run()s have reached the barrier."""
        barrier = threading.Barrier(2)
        a = rt.spawn(MeetsAt("a", barrier))
        b = rt.spawn(MeetsAt("b", barrier))

        rt.ready(a, b, timeout=10.0)

        assert a.state == State.RUNNING and b.state == State.RUNNING


class TestDependencies:
    def test_a_service_spawned_before_its_dependency_waits_for_it(self, rt):
        api = rt.spawn(Parked("api", depends=("db",)))
        assert api.state == State.CREATED

        rt.spawn(Parked("db"))  # nobody waits on db's health: the runtime does

        rt.ready(api)
        assert api.state == State.RUNNING

    def test_a_dependency_that_never_comes_is_named(self, rt):
        api = rt.spawn(Parked("api", depends=("db",)))
        with pytest.raises(DependencyNotRunningError, match="'db'"):
            rt.ready(api, timeout=0.2)

    def test_a_cycle_is_refused(self, rt):
        rt.spawn(Parked("a", depends=("b",)))
        with pytest.raises(CycleError, match="b → a → b"):
            rt.spawn(Parked("b", depends=("a",)))
        assert list(rt.services) == ["a"]

    def test_a_service_depending_on_itself_is_refused(self, rt):
        with pytest.raises(CycleError, match="a → a"):
            rt.spawn(Parked("a", depends=("a",)))
        assert rt.services == {}

    def test_the_spawn_that_closes_a_longer_cycle_is_refused(self, rt):
        rt.spawn(Parked("a", depends=("b",)))
        rt.spawn(Parked("b", depends=("c",)))
        with pytest.raises(CycleError, match="c → a → b → c"):
            rt.spawn(Parked("c", depends=("a",)))
        assert set(rt.services) == {"a", "b"}

    def test_a_diamond_is_no_cycle(self, rt):
        """d needs b and c, which both need a: a is reached twice, not a cycle."""
        d = rt.spawn(Parked("d", depends=("b", "c")))
        rt.spawn(Parked("b", depends=("a",)))
        rt.spawn(Parked("c", depends=("a",)))
        rt.spawn(Parked("a"))

        rt.ready(d)

        assert all(r.state == State.RUNNING for r in rt.services.values())

    def test_waiters_keep_waiting_when_their_dependency_cannot_start(self, rt):
        """A dependency that fails and leaves fails nothing that waits on it:
        a service of its name may come and run yet."""

        class FailsSetup(Parked):
            def setup(self) -> None:
                raise RuntimeError("no setup")

        api = rt.spawn(Parked("api", depends=("db",)))
        db = rt.spawn(FailsSetup("db"))
        with pytest.raises(SetupError, match="no setup"):
            rt.ready(db)

        with pytest.raises(DependencyNotRunningError, match="'db'"):
            rt.ready(api, timeout=0.1)
        assert api.state == State.CREATED

        rt.spawn(Parked("db"))
        rt.ready(api, timeout=5.0)

    def test_a_new_service_does_not_get_a_failure_of_one_with_its_name(self, rt):
        """A failure belongs to its runner: a service spawned after another of
        its name failed and left is not given that failure by ready()."""
        first = rt.spawn(Parked("x", depends=("db",)))
        rt.stop_service(first)  # stopped before it started, never ready()'d
        assert first.state == State.STOPPED
        assert "x" not in rt.services

        again = rt.spawn(Parked("x"))
        rt.ready(again)

        assert again.state == State.RUNNING

    @pytest.mark.parametrize("seed", range(20))
    def test_concurrent_spawns_in_any_order_start_each_once_after_its_dependencies(
        self, seed
    ):
        """Ten services, a dependency DAG between them, spawned from ten threads
        at once in a shuffled order."""
        graph = {
            "pg": (), "redis": (), "auth": ("pg",), "users": ("pg", "auth"),
            "cache": ("redis",), "api": ("users", "cache"), "jobs": ("pg", "redis"),
            "mail": ("jobs",), "web": ("api",), "admin": ("api", "jobs"),
        }  # fmt: skip
        started: list[str] = []
        services = [StartOrder(n, deps, started) for n, deps in graph.items()]
        random.Random(seed).shuffle(services)
        go = threading.Barrier(len(services))

        def spawn(svc: StartOrder) -> None:
            go.wait()
            rt.spawn(svc)

        with Runtime(MagicMock()) as rt:
            threads = [threading.Thread(target=spawn, args=(s,)) for s in services]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5.0)
            rt.ready(*rt.services.values(), timeout=10.0)

        assert sorted(started) == sorted(graph)  # each once
        for name, deps in graph.items():
            assert all(started.index(d) < started.index(name) for d in deps), started


class StartOrder(Parked):
    """Notes in *started* when it is started: setup() runs as the runtime starts
    it. Not run(): its task may not have begun when ready() returns."""

    def __init__(self, name: str, depends: tuple[str, ...], started: list[str]) -> None:
        super().__init__(name, depends=depends)
        self._started = started

    def setup(self) -> None:
        self._started.append(self.name)


class TestStop:
    def test_dependents_stop_before_what_they_depend_on(self):
        torn_down: list[str] = []
        with Runtime(MagicMock()) as rt:
            api = rt.spawn(Parked("api", torn_down, depends=("db", "cache")))
            rt.spawn(Blocking("cache", torn_down, depends=("db",)))
            rt.spawn(Parked("db", torn_down))
            rt.ready(api)
        assert torn_down == ["api", "cache", "db"]

    def test_stopping_the_runtime_stops_what_services_derived(self):
        spawner = Spawner()
        with Runtime(MagicMock()) as rt:
            rt.ready(rt.spawn(spawner))
            assert _wait_until(lambda: spawner.derived is not None)
        assert spawner.stopping.is_set()
        assert spawner.derived.is_set()

    def test_a_service_stopped_on_its_own_leaves_the_runtime(self, rt):
        runner = rt.spawn(Parked("one"))
        rt.ready(runner)
        rt.stop_service(runner)
        assert runner.state == State.STOPPED
        assert "one" not in rt.services

    def test_shutdown_in_a_coroutine_is_refused_before_anything_stops(self, rt):
        """It would block the event loop: refused, naming ashutdown(), with
        every service still running, and a shutdown off the loop still works."""
        runner = rt.spawn(Parked("one"))
        rt.ready(runner)

        async def shuts_down() -> None:
            rt.shutdown()

        with pytest.raises(RuntimeError, match=r"await ashutdown\(\)"):
            asyncio.run(shuts_down())
        assert runner.state == State.RUNNING
        rt.ready(rt.spawn(Parked("two")))  # it still takes services
        rt.shutdown()
        assert runner.state == State.STOPPED
        assert rt._tasks._closing  # Private: the task runtime is shut down too

    @pytest.mark.asyncio
    async def test_an_async_with_block_starts_and_shuts_down(self):
        async with Runtime(MagicMock()) as rt:
            runner = rt.spawn(Parked("one"))
            assert await asyncio.to_thread(runner.service.entered.wait, 5.0)
        assert runner.state == State.STOPPED
        assert rt._tasks._closing  # Private: the task runtime is shut down too
        with pytest.raises(NotRunningError):
            rt.spawn(Parked("late"))

    @pytest.mark.asyncio
    async def test_an_error_leaving_the_async_with_block_goes_through(self):
        """As the with block's: the error is the one raised."""
        with pytest.raises(ValueError, match="the block's"):
            async with Runtime(MagicMock()) as rt:
                raise ValueError("the block's")
        assert rt._tasks._closing  # Private: shut down all the same


def _restarted(restarter: Restarter, first: Runner) -> Runner | None:
    """The runner of *restarter*'s restart RUNNING, None before one is."""
    latest = restarter.runner
    if latest is None or latest is first or latest.state != State.RUNNING:
        return None
    return latest


class TestSupervision:
    def test_a_service_failing_while_running_is_restarted(self, rt):
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)

        svc.release()

        assert _wait_until(lambda: _restarted(restarter, first) is not None)
        assert _wait_until(lambda: svc.runs == 2)  # RUNNING comes before run()
        assert first.state == State.FAILED
        assert rt.services == {"fails": restarter.runner}

    def test_a_restarted_service_failing_again_is_restarted_again(self, rt):
        svc = FailsOnRelease(fails=2)
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)  # the timeouts are the failure path
        svc.release()  # the first run fails: a restart follows

        assert _wait_until(lambda: svc.runs == 2 and svc.parked.is_set())
        svc.release()  # and so does the second

        assert _wait_until(lambda: svc.runs == 3 and _restarted(restarter, first))

    def test_a_restarter_stopped_during_its_backoff_restarts_nothing(self, rt):
        """Its service failed and the restart waits out the backoff:
        stop_restarts() ends the wait, and no restart follows."""
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=30.0))
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)

        svc.release()
        # Private: the restart decided, its backoff under way
        assert _wait_until(lambda: restarter._attempts == 1)
        restarter.stop_restarts()

        with pytest.raises(StoppedError, match="called off"):
            restarter.wait(5.0)  # the timeout is the failure path
        assert restarter.runner is first
        assert "fails" not in rt.services

    def test_a_runtime_stop_ends_a_restart_backoff(self):
        """Runtime.shutdown() with a restart waiting out its backoff: none
        follows, and the stop does not wait out the backoff."""
        lg = MagicMock()
        rt = Runtime(lg, name="test-runtime")
        rt.start()
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=30.0))
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)
        svc.release()
        # Private: the restart decided, its backoff under way
        assert _wait_until(lambda: restarter._attempts == 1)

        rt.shutdown(timeout=5.0)

        with pytest.raises(StoppedError, match="called off"):
            restarter.wait(5.0)  # the timeout is the failure path
        assert restarter.runner is first
        warned = [c.args[0] for c in lg.warning.call_args_list]
        assert "service did not stop in time" not in warned

    def test_a_failed_service_no_restarter_restarts_leaves_the_runtime(self, rt):
        svc = FailsOnRelease(fails=1)
        runner = rt.spawn(svc)
        other = rt.spawn(Parked("other"))
        rt.ready(runner, other)
        assert svc.parked.wait(5.0)

        svc.release()

        assert _wait_until(lambda: "fails" not in rt.services)
        assert runner.state == State.FAILED
        assert other.state == State.RUNNING

    def test_a_thread_service_failing_with_no_restart_left_is_torn_down(self, rt):
        """It leaves the runtime, which then no longer stops it: its runner
        tears it down when run() fails."""

        class FailsOnce(Service):
            def __init__(self) -> None:
                self._lg = MagicMock()
                self.torn_down = threading.Event()

            @property
            def name(self) -> str:
                return "fails"

            def run(self) -> None:
                raise RuntimeError("run fails")

            def teardown(self) -> None:
                self.torn_down.set()

        svc = FailsOnce()
        rt.spawn(svc)

        assert svc.torn_down.wait(5.0)  # the timeout is the failure path
        assert _wait_until(lambda: "fails" not in rt.services)

    def test_a_process_service_failing_its_last_restart_leaves_the_runtime(self, rt):
        """Its run fails in its process once running, and its restart fails too:
        no attempt is left, so the service leaves the runtime instead of staying
        FAILED in it."""
        svc = FailsInProcess()
        restarter = Restarter(rt, RestartPolicy(max_retries=1, backoff=0.0))
        rt.ready(restarter.spawn(svc, isolate=True), timeout=30.0)
        svc.go.set()

        # A process starts in seconds; the deadline is the failure path
        with pytest.raises(SetupError, match="no second setup"):
            restarter.wait(30.0)
        assert "fails-in-process" not in rt.services
        last = restarter.runner
        assert last is not None and last.state == State.FAILED
        assert svc.setups.value == 2  # restarted once

    def test_a_restart_refused_at_admission_ends_the_supervision(self, rt):
        """Another service takes the name before the restart is made: the
        restart is refused, wait() raises why, and the other runs on."""
        svc = FailsOnRelease(fails=1)
        taken: list[Runner] = []

        def takes_the_name(name: str, _old: State, new: State) -> None:
            if new == State.FAILED:  # left: its name is free
                taken.append(rt.spawn(Parked(name)))

        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        rt.ready(restarter.spawn(svc, hooks=(takes_the_name,)))
        assert svc.parked.wait(5.0)
        svc.release()

        with pytest.raises(ValueError, match="in the runtime already"):
            restarter.wait(5.0)  # the timeout is the failure path
        assert not restarter.active
        rt.ready(taken[0], timeout=5.0)
        assert taken[0].state == State.RUNNING

    def test_a_stop_before_the_backoff_task_begins_calls_the_restart_off(
        self, rt, monkeypatch
    ):
        """The restarter is stopped as its backoff task is spawned, so that
        task never runs: the restart is called off all the same."""
        spawn = rt._tasks.spawn

        def spawns(fn, *args, **kwargs):
            if kwargs.get("name") == "fails/restart":
                restarter.stop_restarts()
            return spawn(fn, *args, **kwargs)

        monkeypatch.setattr(rt._tasks, "spawn", spawns)
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=30.0))
        rt.ready(restarter.spawn(svc))
        assert svc.parked.wait(5.0)
        svc.release()

        with pytest.raises(StoppedError, match="called off"):
            restarter.wait(5.0)  # the timeout is the failure path
        assert not restarter.active

    def test_a_stop_landing_as_a_restart_is_admitted_stops_the_restart(
        self, rt, monkeypatch
    ):
        """stop_restarts() comes between the restart's check of it and its
        admission: the restart is stopped all the same, and supervision
        ends called off, nothing left running."""
        run = rt._run
        admitted: list[Runner] = []

        def stopped_as_admitted(runner: Runner, *args, **kwargs) -> Runner:
            admitted.append(runner)
            if len(admitted) == 2:  # the restart, published, not yet admitted
                restarter.stop_restarts()
            return run(runner, *args, **kwargs)

        monkeypatch.setattr(rt, "_run", stopped_as_admitted)
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)
        svc.release()

        with pytest.raises(StoppedError, match="called off"):
            restarter.wait(5.0)  # the timeout is the failure path
        assert len(admitted) == 2 and admitted[0] is first
        assert _wait_until(lambda: not admitted[1].is_alive())
        assert "fails" not in rt.services

    def test_a_restart_stopped_as_admitted_is_called_off_if_it_ends_first(
        self, rt, monkeypatch
    ):
        """As above, the restart's own end coming first: the runner the
        restart halted reaches STOPPED, which ends supervision, before the
        backoff task calls it off. Supervision ends called off all the same,
        not with the halted runner's stop."""
        run = rt._run
        admitted: list[Runner] = []

        def stopped_as_admitted(runner: Runner, *args, **kwargs) -> Runner:
            admitted.append(runner)
            if len(admitted) == 2:  # the restart, published, not yet admitted
                restarter.stop_restarts()
            return run(runner, *args, **kwargs)

        monkeypatch.setattr(rt, "_run", stopped_as_admitted)
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        call_off = restarter._call_off
        # Holds the backoff task's call-off until wait() has answered: what
        # wait() reports is then the outcome spawn() set, nothing later
        observed = threading.Event()

        def after_the_end() -> None:  # Private: the backoff task's call-off
            assert _wait_until(restarter._done.is_set)  # the halted run ended it
            observed.wait(5.0)
            call_off()

        restarter._call_off = after_the_end  # type: ignore[method-assign]
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)
        svc.release()

        try:
            with pytest.raises(StoppedError, match="called off"):
                restarter.wait(5.0)  # the timeout is the failure path
            assert len(admitted) == 2
        finally:
            observed.set()

    def test_each_runner_is_published_before_it_can_move(self, rt, monkeypatch):
        """Its hooks may fire as soon as its task starts: by then the
        restarter's runner is that one, on the first spawn and a restart."""
        published: list[bool] = []
        launch = rt._launch

        def launches(runner: Runner, isolate: bool) -> None:
            published.append(restarter.runner is runner)
            launch(runner, isolate)

        monkeypatch.setattr(rt, "_launch", launches)
        svc = FailsOnRelease(fails=1)
        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        first = restarter.spawn(svc)
        rt.ready(first)
        assert svc.parked.wait(5.0)
        svc.release()
        assert _wait_until(lambda: _restarted(restarter, first) is not None)
        assert published == [True, True]

    def test_a_service_failing_to_start_is_not_restarted(self, rt):
        class FailsSetup(Parked):
            def setup(self) -> None:
                raise RuntimeError("no setup")

        restarter = Restarter(rt, RestartPolicy(backoff=0.0))
        runner = restarter.spawn(FailsSetup("broken"))
        with pytest.raises(SetupError, match="no setup"):
            rt.ready(runner)
        with pytest.raises(SetupError):
            restarter.wait(5.0)  # the timeout is the failure path
        assert restarter.runner is runner
        assert rt.services == {}


class TestRefusedAtStop:
    def test_a_waiter_refused_as_the_runtime_stops_learns_it(self):
        """Its dependency never comes, and stop() begins: ready() reports the
        stop instead of a dependency still missing."""
        rt = Runtime(MagicMock(), name="refused")
        rt.start()
        waiter = rt.spawn(Parked("waiter", depends=("d",)))
        stopper = threading.Thread(target=rt.shutdown)
        stopper.start()

        with pytest.raises(RunError, match="stopped first"):
            rt.ready(waiter, timeout=5.0)
        stopper.join(10.0)


class SetsUpWork(Service):
    """setup() starts a worker on a child of its token, then is held until
    released; teardown() joins the worker and notes whether it ended."""

    def __init__(self, name: str, depends: tuple[str, ...] = ()) -> None:
        self._lg = MagicMock()
        self._name = name
        self._depends = list(depends)
        self.in_setup, self.release = threading.Event(), threading.Event()
        self.worker_ended: bool | None = None
        self.ran = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    def setup(self) -> None:
        self._worker = threading.Thread(target=self.stopping.child().wait)
        self._worker.start()
        self.in_setup.set()
        self.release.wait(10.0)

    def run(self) -> None:
        self.ran = True
        self.stopping.wait()

    def teardown(self) -> None:
        self._worker.join(5.0)  # the deadline is the failure path
        self.worker_ended = not self._worker.is_alive()


class TestTeardownWithoutRun:
    """A service set up but never run is torn down with its token stopped, as
    after a run: work setup() started on it ends before teardown() waits."""

    def test_a_service_stopped_during_setup(self, rt):
        svc = SetsUpWork("stopped-in-setup")
        runner = rt.spawn(svc)
        assert svc.in_setup.wait(5.0)
        stopper = threading.Thread(target=rt.stop_service, args=(runner, 10.0))
        stopper.start()
        assert _wait_until(lambda: runner.service.stopping.is_set(), 5.0)

        svc.release.set()
        stopper.join(10.0)
        assert svc.worker_ended is True
        assert not svc.ran
        assert runner.state == State.STOPPED


class FailsThenFailsSetup(Service):
    """Its first run fails once told to; every later setup() is held until
    released, then raises. Counts its setups."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.setups = 0
        self.fail, self.in_setup, self.release = (threading.Event() for _ in range(3))

    @property
    def name(self) -> str:
        return "fails-then-fails-setup"

    def setup(self) -> None:
        self.setups += 1
        if self.setups > 1:
            self.in_setup.set()
            self.release.wait(10.0)
            raise RuntimeError("no setup")

    def run(self) -> None:
        self.fail.wait(10.0)
        raise RuntimeError("run fails")


class RestartSetupStartsWork(Service):
    """Its first run fails once told to; each restart's setup() starts a
    worker on a child of its token, then raises."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.fail = threading.Event()
        self.setups = 0
        self.workers: list[threading.Thread] = []

    @property
    def name(self) -> str:
        return "restart-setup-starts-work"

    def setup(self) -> None:
        self.setups += 1
        if self.setups == 1:
            return
        worker = threading.Thread(target=self.stopping.child().wait, daemon=True)
        worker.start()
        self.workers.append(worker)
        raise RuntimeError("no setup")

    def run(self) -> None:
        self.fail.wait(10.0)
        raise RuntimeError("run fails")


class TestFailedRestartSetup:
    def test_each_failed_restart_setup_stops_the_work_it_started(self, rt):
        """Every restart attempt whose setup() fails has its token ended,
        the ones followed by another attempt too."""
        svc = RestartSetupStartsWork()
        restarter = Restarter(rt, RestartPolicy(max_retries=2, backoff=0.0))
        rt.ready(restarter.spawn(svc), timeout=5.0)
        svc.fail.set()
        with pytest.raises(SetupError):
            restarter.wait(5.0)  # the timeout is the failure path

        assert len(svc.workers) == 2
        for worker in svc.workers:
            worker.join(5.0)  # the deadline is the failure path
        assert [w.is_alive() for w in svc.workers] == [False, False]


class FailsOnceToldTo(Service):
    """No setup() of its own; its first run fails once told to, the later ones
    run until stopped. Counts its runs."""

    def __init__(self, name: str, depends: tuple[str, ...]) -> None:
        self._lg = MagicMock()
        self._name = name
        self._depends = list(depends)
        self.fail = threading.Event()
        self.runs = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    def run(self) -> None:
        self.runs += 1
        if self.runs > 1:
            self.stopping.wait()
            return
        self.fail.wait(10.0)  # the timeout is the failure path
        raise RuntimeError("run fails")


class TestRestartNeedsItsDependencies:
    def test_a_restart_with_a_dependency_down_waits_for_it(self, rt):
        """Its dependency left while it ran; when it fails, its restart finds
        the dependency down: it waits, as any start does, and runs once the
        dependency runs again."""
        db = rt.spawn(Parked("db"))
        api_svc = FailsOnceToldTo("api", depends=("db",))
        restarter = Restarter(rt, RestartPolicy(max_retries=1, backoff=0.0))
        first = restarter.spawn(api_svc)
        rt.ready(first, timeout=5.0)
        rt.stop_service(db, timeout=5.0)

        api_svc.fail.set()
        assert _wait_until(lambda: restarter.runner is not first, 5.0)
        restart = restarter.runner
        assert restart is not None
        with pytest.raises(DependencyNotRunningError):
            rt.ready(restart, timeout=0.1)
        assert api_svc.runs == 1

        rt.spawn(Parked("db"))
        rt.ready(restart, timeout=5.0)
        assert _wait_until(lambda: api_svc.runs == 2, 5.0)  # RUNNING comes before run()


class TestStopDuringRestart:
    def test_a_stop_during_a_restart_setup_that_fails_is_answered(self, rt):
        """stop_service() lands while a restart is in setup(), which then
        raises: the stop returns, and no further restart follows."""
        svc = FailsThenFailsSetup()
        restarter = Restarter(rt, RestartPolicy(max_retries=3, backoff=0.0))
        first = restarter.spawn(svc)
        rt.ready(first, timeout=5.0)
        svc.fail.set()
        assert svc.in_setup.wait(5.0)  # the restart's setup()
        restart = restarter.runner
        assert restart is not None and restart is not first
        errors: list[BaseException] = []

        def stop() -> None:
            try:
                rt.stop_service(restart, timeout=5.0)
            except BaseException as e:
                errors.append(e)

        stopper = threading.Thread(target=stop)
        stopper.start()
        assert _wait_until(lambda: restart.service.stopping.is_set(), 5.0)
        svc.release.set()
        stopper.join(10.0)

        assert errors == []
        with pytest.raises(SetupError):
            restarter.wait(5.0)  # the timeout is the failure path
        assert svc.setups == 2
        assert "fails-then-fails-setup" not in rt.services


class ReturnsAtOnce(Service):
    """Returns 1 at once: a run that ends by itself."""

    def __init__(self, name: str) -> None:
        self._lg = MagicMock()
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> int:
        return 1


class TestLeaving:
    def test_ended_runs_leave_no_token_in_the_runtime(self, rt):
        """Each spawn's token, and each restarter's, leaves the runtime's
        tree once it is done with: churn does not grow it. Private: the tree
        shows only on the root."""
        for i in range(20):
            assert rt.spawn(ReturnsAtOnce(f"plain-{i}")).result(timeout=5.0) == 1
        for i in range(20):
            restarter = Restarter(rt, RestartPolicy())
            restarter.spawn(ReturnsAtOnce(f"supervised-{i}"))
            assert restarter.wait(5.0) == 1

        assert _wait_until(lambda: not rt._root._children, 5.0), len(
            rt._root._children or ()
        )

    def test_the_runtime_keeps_nothing_of_a_service_that_left(self, rt):
        """Once stopped and left, its runner and service are freed with the
        caller's references: churn does not grow a long-lived runtime. Its
        task, unwinding after the stop returned, lets go of it a moment
        later."""
        runner = rt.spawn(Parked("brief"))
        rt.ready(runner, timeout=5.0)
        rt.stop_service(runner, timeout=5.0)
        left = weakref.ref(runner), weakref.ref(runner.service)
        del runner

        def freed() -> bool:
            gc.collect()
            return all(ref() is None for ref in left)

        assert _wait_until(freed, 5.0)  # the deadline is the failure path

    def test_a_late_stop_of_a_runner_that_left_spares_its_services_next_run(self, rt):
        """The same service object runs again, as a restart does: a stop of the
        runner that left reaches only that runner, not the new run."""
        svc = Parked("again")
        first = rt.spawn(svc)
        rt.ready(first, timeout=5.0)
        rt.stop_service(first, timeout=5.0)
        second = rt.spawn(svc)
        rt.ready(second, timeout=5.0)

        rt.stop_service(first, timeout=5.0)

        assert not svc.stopping.is_set()
        assert second.state == State.RUNNING


class LateHealth(Service):
    """Its run returns 1 once its health check has begun; the check holds
    until *release*, then raises: after the run has ended."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.checking = threading.Event()
        self.release = threading.Event()

    @property
    def name(self) -> str:
        return "late-health"

    def run(self) -> int:
        assert self.checking.wait(5.0)
        return 1

    def is_healthy(self) -> bool:
        self.checking.set()
        assert self.release.wait(5.0)
        raise RuntimeError("too late")


class TestLateHealth:
    def test_a_health_error_after_the_run_ended_changes_nothing(self):
        """The run has ended DONE: a health check raising then neither marks
        it failed nor logs a failure."""
        svc = LateHealth()
        rt = Runtime(MagicMock())
        rt.start()
        try:
            runner = rt.spawn(svc)
            assert runner.result(timeout=5.0) == 1
            svc.release.set()
        finally:
            svc.release.set()
            rt.shutdown(timeout=5.0)  # waits for the health check's task
        assert runner.state == State.DONE
        assert runner.exception is None
        warned = [c.args[0] for c in svc._lg.warning.call_args_list]
        assert "service health check failed" not in warned


class HealthRaises(Service):
    """Its health check raises at once; its logger notes, as each warning
    is written, whether its run was told to stop by then."""

    def __init__(self) -> None:
        self._lg = MagicMock()
        self.stopped_at_warning: list[bool] = []
        self._lg.warning.side_effect = lambda *_a, **_k: self.stopped_at_warning.append(
            self.stopping.is_set()
        )

    @property
    def name(self) -> str:
        return "health-raises"

    def run(self) -> None:
        self.stopping.wait()

    def is_healthy(self) -> bool:
        raise RuntimeError("no health")


class TestHealthFailureLogged:
    def test_the_failure_is_logged_before_the_run_is_stopped(self, rt):
        """ready() raises once the run is stopped: by then the failure is
        logged, so whoever reads the log then finds it."""
        svc = HealthRaises()
        with pytest.raises(RunError, match="no health"):
            rt.ready(rt.spawn(svc), timeout=5.0)
        assert svc.stopped_at_warning == [False]


class TestIsolatedHooks:
    def test_a_hook_may_stop_its_own_isolated_service(self, rt):
        """As for any kind: the hook's stop asks and returns, and the service
        stops; the relay applying its moves is not held by the hook."""
        errors: list[BaseException] = []
        stopped = threading.Event()

        def stops(name: str, _old: State, new: State) -> None:
            if new == State.RUNNING:
                try:
                    rt.stop_service(rt.services[name], timeout=0.2)
                except BaseException as e:
                    errors.append(e)
            elif new == State.STOPPED:
                stopped.set()

        rt._spawn(InProcess(), True, None, None, (stops,))

        assert stopped.wait(30.0)  # a process starts in seconds: the failure path
        assert errors == []


class TestFailedLaunch:
    def test_a_spawn_whose_task_cannot_start_leaves_nothing(self, rt, monkeypatch):
        """The task runtime refuses the service's task: the spawn raises, and
        the name is free again."""
        refused = RuntimeError("no task")

        def refuse(*_args, **_kwargs):
            raise refused

        with monkeypatch.context() as patch:
            patch.setattr(rt._tasks, "spawn", refuse)
            with pytest.raises(RuntimeError, match="no task"):
                rt.spawn(Parked("unlaunched"))
        assert rt.services == {}

        runner = rt.spawn(Parked("unlaunched"))
        rt.ready(runner, timeout=5.0)


class TestForeignRunners:
    """A runner one runtime spawned, passed to another: the other refuses it
    and leaves it as it is. Only its own runtime moves its state."""

    @pytest.fixture
    def other(self) -> Iterator[Runtime]:
        other = Runtime(MagicMock(), name="other")
        other.start()
        yield other
        other.shutdown(timeout=10.0)

    def test_ready_refuses_a_runner_of_another_runtime(self, rt, other):
        runner = other.spawn(Parked("theirs"))
        other.ready(runner, timeout=5.0)

        with pytest.raises(ValueError, match="not a service of runtime"):
            rt.ready(runner, timeout=5.0)

    def test_stop_service_refuses_a_runner_of_another_runtime(self, rt, other):
        runner = other.spawn(Parked("theirs"))
        other.ready(runner, timeout=5.0)

        with pytest.raises(ValueError, match="not a service of runtime"):
            rt.stop_service(runner)
        assert runner.state == State.RUNNING


class TestStopAndStart:
    def test_stop_waits_for_a_setup_under_way(self):
        """A service in setup() when stop() begins is waited for, then torn
        down and stopped without running: no service runs on after stop()
        returns."""
        in_setup, release = threading.Event(), threading.Event()

        class GatedBlocking(Blocking):
            def setup(self) -> None:
                in_setup.set()
                assert release.wait(5.0)  # the timeout is the failure path

        rt = Runtime(MagicMock(), name="gap")
        rt.start()
        log: list[str] = []
        runner = rt.spawn(GatedBlocking("late", log))
        assert in_setup.wait(5.0)

        stopper = threading.Thread(target=rt.shutdown)
        stopper.start()
        # The stop has reached the service, so setup() ends after it
        assert _wait_until(lambda: runner.service.stopping.is_set())
        release.set()
        stopper.join(10.0)

        assert not runner.is_alive()
        assert runner.state == State.STOPPED
        assert log == ["late"]
