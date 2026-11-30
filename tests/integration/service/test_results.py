# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's result: what its run returned, collected with Runner.result()
or aresult() once it has left the runtime, or why it has none."""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import StoppedError
from appinfra.service import (
    AsyncService,
    ChildFailedError,
    RestartPolicy,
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

    def test_a_stopped_service_has_no_result(self, rt: Runtime) -> None:
        runner = rt.spawn(Blocks("blocks"))
        rt.ready(runner)
        rt.stop_service(runner)
        with pytest.raises(StoppedError):
            runner.result(timeout=DUE)

    def test_a_running_service_times_out(self, rt: Runtime) -> None:
        runner = rt.spawn(Blocks("blocks"))
        rt.ready(runner)
        with pytest.raises(TimeoutError):
            runner.result(timeout=0)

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
