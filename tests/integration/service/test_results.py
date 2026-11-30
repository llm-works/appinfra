# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's result: what its run returned, collected with Runner.result()
or aresult() once it has left the runtime, or why it has none."""

from __future__ import annotations

import threading
import traceback
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, ChanClosedError, StoppedError
from appinfra.service import (
    AsyncService,
    ChildFailedError,
    RestartPolicy,
    RunError,
    Runner,
    Runtime,
    Service,
    State,
)

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0

NO_RESTART = RestartPolicy(restart_on_failure=False)


class Returns(Service):
    """Returns *value* once *go* is set, at once without one."""

    def __init__(
        self, name: str, value: Any, go: threading.Event | None = None
    ) -> None:
        self._lg = MagicMock()
        self._name = name
        self._value = value
        self._go = go

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> Any:
        if self._go is not None:
            assert self._go.wait(DUE)
        return self._value


class ReturnsIsolated(Returns):
    """Returns, with a real logger: it is pickled into its own process."""

    def __init__(self, name: str, value: Any) -> None:
        super().__init__(name, value)
        self._lg = Logger(name="test")


class Fails(Service):
    """Raises once running."""

    def __init__(self) -> None:
        self._lg = MagicMock()

    @property
    def name(self) -> str:
        return "fails"

    def run(self) -> None:
        raise RuntimeError("run failed")


class FalsyError(Exception):
    """An error that tests false, as one defining __bool__ may."""

    def __bool__(self) -> bool:
        return False


class FailsFalsy(Service):
    """Raises a FalsyError once running."""

    def __init__(self) -> None:
        self._lg = MagicMock()

    @property
    def name(self) -> str:
        return "fails-falsy"

    def run(self) -> None:
        raise FalsyError("tests false")


class Blocks(Service):
    """Runs until stopped."""

    def __init__(self, name: str) -> None:
        self._lg = MagicMock()
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.stopping.wait()


class Stubborn(Service):
    """Runs until *release* is set, whatever its token says."""

    def __init__(self, release: threading.Event) -> None:
        self._lg = MagicMock()
        self._release = release

    @property
    def name(self) -> str:
        return "stubborn"

    def run(self) -> None:
        assert self._release.wait(DUE)


class Collects(Service):
    """Spawns a child returning *value* and returns what it collects."""

    def __init__(self, value: Any) -> None:
        self._lg = MagicMock()
        self._value = value

    @property
    def name(self) -> str:
        return "collects"

    def run(self) -> Any:
        child = self.spawn(Returns("child", self._value))
        return child.result(timeout=DUE)


class AsyncCollects(AsyncService):
    """Spawns a child returning *value* and awaits its result."""

    def __init__(self, value: Any) -> None:
        self._lg = MagicMock()
        self._value = value

    @property
    def name(self) -> str:
        return "async-collects"

    async def run(self) -> Any:
        child = await self.aspawn(Returns("async-child", self._value))
        return await child.aresult(timeout=DUE)


class WaitsOn(Service):
    """Waits for the result of *other*, a service it did not spawn, and
    keeps what its wait raised."""

    def __init__(self, other: Runner) -> None:
        self._lg = MagicMock()
        self._other = other
        self.waiting = threading.Event()
        self.raised: BaseException | None = None

    @property
    def name(self) -> str:
        return "waits-on"

    def run(self) -> None:
        self.waiting.set()
        try:
            self._other.result(timeout=DUE)
        except BaseException as e:
            self.raised = e


class Raises(Service):
    """Once *go* is set, returns the result of *other*, letting what that
    raises end its run."""

    def __init__(self, other: Runner, go: threading.Event) -> None:
        self._lg = MagicMock()
        self._other = other
        self._go = go

    @property
    def name(self) -> str:
        return "raises"

    def run(self) -> Any:
        assert self._go.wait(DUE)
        return self._other.result(timeout=DUE)


class TestResult:
    def test_a_returned_value_is_the_result(self, rt: Runtime) -> None:
        go = threading.Event()
        runner = rt.spawn(Returns("returns", {"n": 1}, go))
        rt.ready(runner)
        go.set()
        assert runner.result(timeout=DUE) == {"n": 1}
        assert runner.state == State.DONE

    def test_a_run_returning_before_it_is_healthy_is_done(self, rt: Runtime) -> None:
        """A job may finish before its health check: a clean end, not a
        failed start."""
        runner = rt.spawn(Returns("quick", 42))
        assert runner.result(timeout=DUE) == 42
        assert runner.state == State.DONE

    def test_a_failed_run_raises_its_error(self, rt: Runtime) -> None:
        runner = rt.spawn(Fails(), NO_RESTART)
        with pytest.raises(RuntimeError, match="run failed"):
            runner.result(timeout=DUE)

    def test_reading_a_failed_result_again_does_not_grow_its_traceback(
        self, rt: Runtime
    ) -> None:
        """Each read raises the run's error from the run's own frames: earlier
        reads leave none of theirs on it."""
        runner = rt.spawn(Fails(), NO_RESTART)
        frames: list[list[str]] = []
        for _ in range(3):
            with pytest.raises(RuntimeError, match="run failed") as caught:
                runner.result(timeout=DUE)
            frames.append([f.name for f in traceback.extract_tb(caught.tb)])
        assert frames[0] == frames[1] == frames[2], frames
        assert "run" in frames[0]  # Fails.run(), where it was raised

    def test_a_failed_runs_error_is_raised_even_if_it_tests_false(
        self, rt: Runtime
    ) -> None:
        runner = rt.spawn(FailsFalsy(), NO_RESTART)
        with pytest.raises(FalsyError, match="tests false"):
            runner.result(timeout=DUE)

    def test_a_stopped_service_has_no_result(self, rt: Runtime) -> None:
        runner = rt.spawn(Blocks("blocks"))
        rt.ready(runner)
        rt.stop_service(runner)
        with pytest.raises(StoppedError):
            runner.result(timeout=DUE)

    def test_a_run_raising_another_services_stopped_error_fails(
        self, rt: Runtime
    ) -> None:
        """The StoppedError is the other service's: this run was not told to
        stop, and fails with it."""
        other = rt.spawn(Blocks("other"))
        rt.ready(other)
        rt.stop_service(other)
        go = threading.Event()
        runner = rt.spawn(Raises(other, go), NO_RESTART)
        rt.ready(runner)
        go.set()
        with pytest.raises(StoppedError, match="'other' was stopped"):
            runner.result(timeout=DUE)
        assert runner.state == State.FAILED

    def test_a_running_service_times_out(self, rt: Runtime) -> None:
        runner = rt.spawn(Blocks("blocks"))
        rt.ready(runner)
        with pytest.raises(TimeoutError):
            runner.result(timeout=0)

    def test_a_timeout_holds_while_the_runtime_is_busy(self, rt: Runtime) -> None:
        """The runtime's task is held in a state hook: a result() with no time
        to wait still times out at once, not once the hook returns."""
        runner = rt.spawn(Blocks("polled"))
        rt.ready(runner)
        entered, hold, done = (threading.Event() for _ in range(3))
        busy = rt.spawn(Blocks("busy"))

        def holds(name: str, old: State, new: State) -> None:
            if new == State.RUNNING:
                entered.set()
                # Only the finally below releases it: the runtime stays busy for
                # as long as the assertion waits
                hold.wait()

        def poll() -> None:
            with pytest.raises(TimeoutError):
                runner.result(timeout=0)
            done.set()

        busy.on_state_change(holds)
        try:
            # ready() starts the health check; the move to RUNNING then holds
            # the runtime's task in the hook, and ready() with it
            threading.Thread(target=rt.ready, args=(busy,), daemon=True).start()
            assert entered.wait(DUE)
            threading.Thread(target=poll, daemon=True).start()
            assert done.wait(DUE), "result(timeout=0) waited on the busy runtime"
        finally:
            hold.set()

    def test_a_parent_failed_by_a_child_raises_child_failed(self, rt: Runtime) -> None:
        class FailsItsChild(Service):
            _lg = MagicMock()

            @property
            def name(self) -> str:
                return "parent"

            def run(self) -> None:
                self.spawn(Fails(), NO_RESTART)
                self.stopping.wait()

        runner = rt.spawn(FailsItsChild(), NO_RESTART)
        with pytest.raises(ChildFailedError):
            runner.result(timeout=DUE)

    def test_the_result_outlives_the_runtime(self) -> None:
        """Collected after the runtime stopped: every service has left, and
        its end is read from the runner."""
        with Runtime(MagicMock()) as rt:
            runner = rt.spawn(Returns("returns", "kept"))
            assert runner.result(timeout=DUE) == "kept"
        assert runner.result(timeout=0) == "kept"

    def test_a_wait_on_a_service_the_stop_gave_up_on_is_answered(
        self, rt: Runtime
    ) -> None:
        """The wait was asked before the runtime stopped; the service never
        left, yet the wait ends as one asked after the stop does."""
        release = threading.Event()
        runner = rt.spawn(Stubborn(release))
        try:
            rt.ready(runner)
            assert runner._owner is not None
            # The wait a result() makes, asked ahead of the stop
            left = runner._owner.ask_end(runner).recv(timeout=DUE)
            assert left is not None
            rt.stop(timeout=0)
            with pytest.raises(ChanClosedError):
                left.recv(timeout=DUE)
            with pytest.raises(RunError, match="stubborn: the runtime stopped"):
                runner.result(timeout=DUE)
        finally:
            release.set()

    def test_a_result_wait_given_up_leaves_nothing_behind(self, rt: Runtime) -> None:
        """Polled with no time to wait: every call shares the one wait on the
        service, which closes as it leaves."""
        runner = rt.spawn(Blocks("polled"))
        rt.ready(runner)
        for _ in range(100):
            with pytest.raises(TimeoutError):
                runner.result(timeout=0)
        assert rt.services  # a round trip: the polls' requests are handled
        assert runner._owner is not None
        waits = runner._owner._ends  # type: ignore[attr-defined]
        assert isinstance(waits[runner], Chan), type(waits[runner])
        rt.stop_service(runner)
        assert runner not in waits


class TestCollect:
    def test_a_parent_collects_its_childs_result(self, rt: Runtime) -> None:
        runner = rt.spawn(Collects("from the child"))
        assert runner.result(timeout=DUE) == "from the child"

    def test_an_async_parent_awaits_its_childs_result(self, rt: Runtime) -> None:
        runner = rt.spawn(AsyncCollects([1, 2]))
        assert runner.result(timeout=DUE) == [1, 2]

    def test_a_wait_in_a_run_ends_when_the_run_is_stopped(self, rt: Runtime) -> None:
        """The other service still runs: the wait ends because the waiting
        run was told to stop."""
        other = rt.spawn(Blocks("other"))
        rt.ready(other)
        waiter = WaitsOn(other)
        runner = rt.spawn(waiter)
        assert waiter.waiting.wait(DUE)
        rt.stop_service(runner)
        assert isinstance(waiter.raised, StoppedError)
        assert other.state == State.RUNNING

    def test_an_isolated_service_returns_across_its_process(self, rt: Runtime) -> None:
        runner = rt.spawn(ReturnsIsolated("isolated", {"pid": "child"}), isolate=True)
        assert runner.result(timeout=DUE) == {"pid": "child"}
