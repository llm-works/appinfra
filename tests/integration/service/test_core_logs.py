# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the manager logs as services fail, are lost, or end cleanly. On the
runtime, the manager's logger a mock the test reads."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, Runtime, TaskDone
from appinfra.service import AsyncService, Services, State
from appinfra.service.errors import HealthCheckError, SetupError
from appinfra.service.manager import Manager
from tests.helpers.service.probes import (
    DUE,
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
    child leaves as its task ended all the same, its failure logged."""
    services, manager_lg = watched
    heard, held = Manager._task_ended, []
    parent_heard: list[bool] = []

    def parent_first(manager: Manager, end: TaskDone) -> None:
        name = end.name or ""
        if name.startswith("kid") and not parent_heard:  # held until the parent's
            held.append(end)
            return
        heard(manager, end)
        if name.startswith("parent"):
            parent_heard.append(True)
            for late in held:
                heard(manager, late)

    monkeypatch.setattr(Manager, "_task_ended", parent_first)
    steps: Chan[str] = Chan(None)
    kid = Probe(lg, "kid", value=ValueError("boom"), steps=steps)
    services.spawn(ReturnsOnceItsKidRuns(lg, kid, steps)).result(DUE)
    services.close()  # every message before it is handled
    assert warnings(manager_lg) == [("service failed", "kid")]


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
