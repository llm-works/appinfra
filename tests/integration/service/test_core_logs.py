# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the manager logs as services fail, are lost, or end cleanly. On the
runtime, the manager's logger a mock the test reads."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    ProcessExitError,
    Runtime,
    StoppedError,
    TaskDone,
)
from appinfra.service import AsyncService, Handle, Services, State
from appinfra.service.errors import HealthCheckError, SetupError
from appinfra.service.manager import Manager
from appinfra.service.messages import Op, key_of
from appinfra.service.monitor import Monitor, Watch
from tests.helpers.service.probes import (
    DUE,
    AsyncProbe,
    Deaf,
    DeafSick,
    Probe,
    Sick,
    SickToTheEnd,
)


@pytest.fixture
def watched(lg: Logger) -> Iterator[tuple[Services, MagicMock]]:
    """Services on the runtime, and the mock logger their manager logs on."""
    manager_lg = MagicMock()
    with Runtime(lg) as rt, Services(manager_lg, rt, on=rt, stop_timeout=DUE) as svcs:
        yield svcs, manager_lg


def warnings(manager_lg: MagicMock) -> list[tuple[str, Any]]:
    """Each warning logged: its message, and the service its extra names."""
    calls = manager_lg.warning.call_args_list
    return [(c.args[0], c.kwargs.get("extra", {}).get("service")) for c in calls]


class TestFailures:
    def test_a_failed_run_is_logged_with_its_error(self, watched, lg):
        services, manager_lg = watched
        error = ValueError("boom")
        with pytest.raises(ValueError):
            services.spawn(Probe(lg, "a", value=error)).result(DUE)
        assert warnings(manager_lg) == [("service failed", "a")]
        assert manager_lg.warning.call_args.kwargs["extra"]["exception"] is error

    def test_a_failed_setup_is_logged_as_a_failed_start(self, watched, lg):
        services, manager_lg = watched
        with pytest.raises(SetupError):
            services.spawn(Probe(lg, "a", setup_error=OSError("no disk"))).healthy(DUE)
        assert warnings(manager_lg) == [("service failed to start", "a")]

    def test_a_failed_teardown_is_logged_by_the_service(self, watched):
        """On its own logger, as a teardown's failure; the manager logs none."""
        services, manager_lg = watched
        service_lg, error = MagicMock(), OSError("no disk")
        probe = Probe(service_lg, "a", value=1, teardown_error=error)
        assert services.spawn(probe).result(DUE) == 1
        extra = {"service": "a", "exception": error}
        service_lg.warning.assert_called_once_with("teardown failed", extra=extra)
        assert warnings(manager_lg) == []

    def test_a_failed_health_check_is_logged_once(self, watched, lg):
        """As the check's failure, not again as the run's."""
        services, manager_lg = watched
        handle = services.spawn(Sick(lg, "a", Chan(None)))
        with pytest.raises(HealthCheckError, match="probe down") as failed:
            handle.result(DUE)
        assert isinstance(failed.value.__cause__, RuntimeError)
        assert warnings(manager_lg) == [("service health check failed", "a")]

    def test_a_failed_health_check_is_logged_before_its_run_has_ended(
        self, watched, lg
    ):
        services, manager_lg = watched
        release: Chan[Any] = Chan(1)
        handle = services.spawn(DeafSick(lg, "a", release))
        try:
            with pytest.raises(HealthCheckError):
                handle.healthy(DUE / 2)  # less than the run takes to end by itself
            # Answered after what the manager was told before it
            services.spawn(Probe(lg, "b", value=1))
            assert warnings(manager_lg) == [("service health check failed", "a")]
            assert handle.state == State.STOPPING
        finally:
            release.send(None)

    def test_a_failed_check_reported_after_its_run_has_ended_is_logged_once(
        self, watched, lg, monkeypatch
    ):
        services, manager_lg = watched
        report = Monitor._tell

        def late(monitor: Monitor, watch: Watch, op: Op, *args: Any) -> None:
            watch.facts.over.wait(DUE)
            report(monitor, watch, op, *args)

        monkeypatch.setattr(Monitor, "_tell", late)
        handle = services.spawn(Sick(lg, "a", Chan(None)))
        with pytest.raises(HealthCheckError):
            handle.result(DUE)
        services.close()
        assert warnings(manager_lg) == [("service health check failed", "a")]

    def test_another_failure_after_a_failed_check_is_logged_too(
        self, watched, lg, monkeypatch
    ):
        """As a worker's that dies before the run it stops has ended."""
        services, manager_lg = watched
        heard = Manager._task_ended

        def as_its_worker_died(manager: Manager, end: TaskDone) -> None:
            heard(manager, dataclasses.replace(end, error=ProcessExitError(1, -9)))

        monkeypatch.setattr(Manager, "_task_ended", as_its_worker_died)
        release: Chan[Any] = Chan(1)
        handle = services.spawn(DeafSick(lg, "a", release))
        with pytest.raises(HealthCheckError):
            handle.healthy(DUE / 2)  # less than the run takes to end by itself
        release.send(None)
        with pytest.raises(ProcessExitError):
            handle.result(5)
        assert warnings(manager_lg) == [
            ("service health check failed", "a"),
            ("service failed", "a"),
        ]

    def test_what_a_run_stopped_by_its_check_raises_is_logged_by_the_service(
        self, watched
    ):
        """On its own logger: the check's failure is what the service left with."""
        services, manager_lg = watched
        service_lg = MagicMock()
        handle = services.spawn(SickToTheEnd(service_lg, "a", Chan(None)))
        with pytest.raises(HealthCheckError):
            handle.result(DUE)
        assert warnings(service_lg) == [("run failed as it was stopped", "a")]
        error = service_lg.warning.call_args.kwargs["extra"]["exception"]
        assert isinstance(error, OSError)
        assert warnings(manager_lg) == [("service health check failed", "a")]

    def test_a_clean_end_logs_no_warning(self, watched, lg):
        services, manager_lg = watched
        assert services.spawn(Probe(lg, "a", value=1)).result(DUE) == 1
        stopped = services.spawn(Probe(lg, "b", park=True))
        stopped.healthy(DUE)
        stopped.stop(DUE)
        services.close()
        manager_lg.warning.assert_not_called()


class TestLost:
    def test_a_lost_service_is_logged_once(self, watched, lg):
        services, manager_lg = watched
        release: Chan[Any] = Chan(1)
        handle = services.spawn(Deaf(lg, "a", release))
        try:
            handle.healthy(DUE)
            with pytest.raises(TimeoutError):
                handle.stop(0)
            services.close()  # the lost service is not stopped again
        finally:
            release.send(None)
        assert warnings(manager_lg) == [("service abandoned", "a")]

    def test_one_lost_after_its_check_failed_has_the_check_logged_too(
        self, watched, lg
    ):
        services, manager_lg = watched
        release: Chan[Any] = Chan(1)
        handle = services.spawn(DeafSick(lg, "a", release))
        try:
            with pytest.raises(HealthCheckError):
                handle.healthy(DUE / 2)  # less than the run takes to end by itself
            with pytest.raises(TimeoutError):
                handle.stop(0)
        finally:
            release.send(None)
        assert warnings(manager_lg) == [
            ("service health check failed", "a"),
            ("service abandoned", "a"),
        ]

    def test_a_tree_not_stopping_in_time_is_lost_whole(self, watched, lg):
        """Parent and child both ignore their stop: both are lost, the child
        first, and the parent stays ABANDONED."""
        services, manager_lg = watched
        release: Chan[Any] = Chan(2)
        kids: Chan[Any] = Chan(None, process=False)
        kid = Deaf(lg, "kid", release)
        parent = services.spawn(Deaf(lg, "parent", release, kid=kid, kids=kids))
        try:
            kids.recv(DUE)  # the child is up
            with pytest.raises(TimeoutError):
                parent.stop(0)
            assert parent.state == State.ABANDONED
        finally:
            release.send(None)
            release.send(None)
        assert warnings(manager_lg) == [
            ("service abandoned", "kid"),
            ("service abandoned", "parent"),
        ]


class ReturnsOnceItsKidRuns(AsyncService):
    """Spawns *kid*, and returns once *steps* says the kid's run began."""

    def __init__(self, lg: Logger, kid: Probe, steps: Chan[str]) -> None:
        self._lg, self._kid, self._steps = lg, kid, steps

    @property
    def name(self) -> str:
        return "parent"

    async def run(self) -> None:
        await self.aspawn(self._kid)
        while await self._steps.arecv(DUE) != "kid run":
            pass


def test_a_childs_end_heard_after_its_parents_is_still_its_own(
    watched, lg, monkeypatch
):
    """An async parent's end may reach the manager before its child's: the
    child leaves as its task ended all the same, its failure logged, and the
    parent after it."""
    services, manager_lg = watched
    heard, held = Manager._task_ended, []
    parent_left: list[bool] = []  # as its end was heard, its child's not yet

    def parent_first(manager: Manager, end: TaskDone) -> None:
        name = end.name or ""
        if name.startswith("kid") and not parent_left:  # held until the parent's
            held.append(end)
            return
        heard(manager, end)
        if name.startswith("parent"):
            key = key_of(name)
            parent_left.append(key is None or manager._registry.live(key) is None)
            for late in held:
                heard(manager, late)

    monkeypatch.setattr(Manager, "_task_ended", parent_first)
    steps: Chan[str] = Chan(None)
    kid = Probe(lg, "kid", value=ValueError("boom"), steps=steps)
    services.spawn(ReturnsOnceItsKidRuns(lg, kid, steps)).result(DUE)
    services.close()  # every message before it is handled
    assert warnings(manager_lg) == [("service failed", "kid")]
    assert parent_left == [False]


class LosesAProcess(AsyncService):
    """Spawns *kid*, keeps its handle in *kids*, and fails as a run does whose
    own process task died."""

    def __init__(self, lg: Logger, kid: AsyncProbe, kids: list[Any]) -> None:
        self._lg, self._kid, self._kids = lg, kid, kids

    @property
    def name(self) -> str:
        return "parent"

    async def run(self) -> None:
        child = await self.aspawn(self._kid)
        await child.ahealthy(DUE)
        self._kids.append(child)
        raise ProcessExitError(1, -9)


def test_a_runs_own_process_exit_error_is_no_dead_worker(watched, lg, monkeypatch):
    """Its child, heard of after it, leaves as it ended: stopped."""
    services, manager_lg = watched
    heard, held = Manager._task_ended, []
    parent_heard = threading.Event()

    def parent_first(manager: Manager, end: TaskDone) -> None:
        name = end.name or ""
        if name.startswith("kid") and not parent_heard.is_set():
            held.append(end)
            return
        heard(manager, end)
        if name.startswith("parent"):
            parent_heard.set()
            for late in held:
                heard(manager, late)

    monkeypatch.setattr(Manager, "_task_ended", parent_first)
    kids: list[Any] = []
    parent = services.spawn(LosesAProcess(lg, AsyncProbe(lg, "kid", park=True), kids))
    with pytest.raises(ProcessExitError):
        parent.result(DUE)
    with pytest.raises(StoppedError):
        kids[0].result(DUE)
    assert warnings(manager_lg) == [("service failed", "parent")]


def test_a_close_waits_for_a_childs_end_heard_after_its_parents(
    watched, lg, monkeypatch
):
    services, manager_lg = watched
    heard, sent_again = Manager._task_ended, []

    async def send_again(manager: Manager, end: TaskDone) -> None:
        while manager._closing is None:
            await asyncio.sleep(0)
        for _ in range(50):  # more than a close that does not wait takes
            await asyncio.sleep(0)
        with contextlib.suppress(ChanClosedError):
            manager._inbox.send(end, timeout=0)

    def kid_later(manager: Manager, end: TaskDone) -> None:
        if (end.name or "").startswith("kid") and not sent_again:
            sending = send_again(manager, end)
            sent_again.append(asyncio.get_running_loop().create_task(sending))
        else:
            heard(manager, end)

    monkeypatch.setattr(Manager, "_task_ended", kid_later)
    release: Chan[Any] = Chan(1)
    kids: Chan[Any] = Chan(None, process=False)
    kid = Probe(lg, "kid", park=True, value=OSError("no disk"))
    parent = services.spawn(Deaf(lg, "parent", release, kid=kid, kids=kids))
    child = kids.recv(DUE)
    release.send(None)  # the parent returns, which stops its child
    services.close()
    assert warnings(manager_lg) == [("service failed", "kid")]
    with pytest.raises(OSError, match="no disk"):
        child.result(0)
    assert parent.state in (State.DONE, State.STOPPED)  # STOPPED: the close was first


@pytest.fixture
def deaf_to_the_kid(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """The manager hears nothing of the kid's end; set once it has heard the
    parent's."""
    heard, parent_heard = Manager._task_ended, threading.Event()

    def without_the_kid(manager: Manager, end: TaskDone) -> None:
        if not (end.name or "").startswith("kid"):
            heard(manager, end)
            parent_heard.set()

    monkeypatch.setattr(Manager, "_task_ended", without_the_kid)
    return parent_heard


def returns_before_its_kid(
    lg: Logger, services: Services, value: Any = None
) -> tuple[Handle, Handle]:
    """A parent whose run has returned, and its kid, which ends with *value*."""
    release: Chan[Any] = Chan(1)
    kids: Chan[Any] = Chan(None, process=False)
    kid = Probe(lg, "kid", park=True, value=value)
    parent = services.spawn(Deaf(lg, "parent", release, kid=kid, kids=kids))
    child = kids.recv(DUE)
    release.send(None)
    return parent, child


def test_a_childs_late_end_is_waited_for_with_no_time_to_stop(lg, monkeypatch):
    """What is on its way is no service slow to stop."""
    heard, parent_heard = Manager._task_ended, threading.Event()
    sent_again: list[asyncio.Task[None]] = []

    async def send_again(manager: Manager, end: TaskDone) -> None:
        while not parent_heard.is_set():
            await asyncio.sleep(0)
        for _ in range(50):  # more than giving up at once takes
            await asyncio.sleep(0)
        manager._inbox.send(end, timeout=0)

    def kid_later(manager: Manager, end: TaskDone) -> None:
        if (end.name or "").startswith("kid") and not sent_again:
            sending = send_again(manager, end)
            sent_again.append(asyncio.get_running_loop().create_task(sending))
            return
        heard(manager, end)
        if (end.name or "").startswith("parent"):
            parent_heard.set()

    monkeypatch.setattr(Manager, "_task_ended", kid_later)
    manager_lg = MagicMock()
    with Runtime(lg) as rt, Services(manager_lg, rt, on=rt, stop_timeout=0) as svcs:
        parent, child = returns_before_its_kid(lg, svcs, OSError("no disk"))
        assert parent.result(5) is None
        with pytest.raises(OSError, match="no disk"):
            child.result(0)
    assert warnings(manager_lg) == [("service failed", "kid")]


class TestChildsEndNeverHeard:
    """The kid is given up on; its parent leaves as it ended."""

    def test_it_is_given_up_on_by_a_stop(self, watched, lg, deaf_to_the_kid):
        services, manager_lg = watched
        parent, child = returns_before_its_kid(lg, services)
        assert deaf_to_the_kid.wait(DUE)
        assert parent.state == State.RUNNING  # until its child has left
        with pytest.raises(TimeoutError):
            parent.stop(0)
        assert (child.state, parent.state) == (State.ABANDONED, State.DONE)
        assert warnings(manager_lg) == [("service abandoned", "kid")]

    def test_it_is_given_up_on_in_time(self, lg, deaf_to_the_kid, monkeypatch):
        monkeypatch.setattr("appinfra.service.manager._REPORTS_TAKE", 0)
        manager_lg = MagicMock()
        with Runtime(lg) as rt, Services(manager_lg, rt, on=rt, stop_timeout=0) as svcs:
            parent, child = returns_before_its_kid(lg, svcs)
            assert parent.result(5) is None
            assert (child.state, parent.state) == (State.ABANDONED, State.DONE)
        assert warnings(manager_lg) == [
            ("service's children did not report in time", "parent"),
            ("service abandoned", "kid"),
        ]


def test_a_failing_close_does_not_replace_the_blocks_error(lg, monkeypatch):
    """Leaving the block by an error raises that error; the close()'s is logged."""
    manager_lg, failure = MagicMock(), RuntimeError("no close")

    def failing() -> None:
        raise failure

    with Runtime(lg) as rt:
        services = Services(manager_lg, rt, on=rt, stop_timeout=DUE)
        monkeypatch.setattr(services, "close", failing)
        with pytest.raises(ValueError, match="boom"), services:
            raise ValueError("boom")
        monkeypatch.undo()
        services.close()
    extra = {"exception": failure}
    manager_lg.warning.assert_called_once_with("services close failed", extra=extra)
