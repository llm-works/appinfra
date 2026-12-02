# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The same rules for every kind of service: a plain one on a thread, an
async one on the loop, and each in a process of its own. Every scenario runs
in all four kinds and must look the same from outside: the transitions its
hooks see, its outcome, and what it logs.

The probes signal over process Chans only, so one class runs unchanged in
every kind, and are module level, so an isolated one pickles."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, StoppedError
from appinfra.service import (
    AsyncService,
    HealthTimeoutError,
    RunError,
    Runner,
    Runtime,
    Service,
    SetupError,
    State,
)
from tests.helpers.service.runner import wait_until

# Seconds a wait expected to end now may take, a process start included:
# the failure path, not a wait
DUE = 30.0

CREATED, INITD, STARTING, RUNNING = (
    State.CREATED,
    State.INITD,
    State.STARTING,
    State.RUNNING,
)
STOPPING, STOPPED = State.STOPPING, State.STOPPED
SET_UP = [(CREATED, INITD), (INITD, STARTING)]
UP = [*SET_UP, (STARTING, RUNNING)]
STOPS = [(RUNNING, STOPPING), (STOPPING, STOPPED)]


@dataclass(frozen=True)
class Kind:
    """How a probe runs: async or not, isolated or not."""

    name: str
    is_async: bool
    isolate: bool


KINDS = [
    Kind("thread", False, False),
    Kind("async", True, False),
    Kind("isolated", False, True),
    Kind("isolated-async", True, True),
]


class _Probe:
    """What every probe shares: its setup as *mode* says. *told* carries what
    it tells the test, *go* what the test tells it."""

    def __init__(self, lg: Logger, mode: str, told: Chan[str], go: Chan[bool]) -> None:
        self._lg = lg
        self._mode = mode
        self._told = told
        self._go = go
        self._healthy = False

    @property
    def name(self) -> str:
        return "probe"

    def setup(self) -> None:
        if self._mode == "setup-fails":
            raise RuntimeError("no setup")
        if self._mode == "setup-parks":
            self._told.send("in setup", timeout=DUE)
            self.stopping.wait(DUE)  # type: ignore[attr-defined]


class _Healthy:
    """A probe's is_healthy(): False until the test says go; *mode*
    health-raises raises instead."""

    _mode: str
    _go: Chan[bool]
    _healthy: bool

    def is_healthy(self) -> bool:
        if self._mode == "health-raises":
            raise RuntimeError("no health")
        if not self._healthy:
            try:
                self._healthy = self._go.recv(timeout=0)
            except TimeoutError:
                return False
        return True


class SyncProbe(_Probe, Service):
    """A plain probe: returns 42, raises, or parks until stopped."""

    def run(self) -> Any:
        if self._mode == "returns":
            return 42
        if self._mode == "raises":
            raise RuntimeError("run fails")
        self.stopping.wait()
        return None


class AsyncProbe(_Probe, AsyncService):
    """An async probe: returns 42, raises, or parks until cancelled."""

    async def run(self) -> Any:
        if self._mode == "returns":
            return 42
        if self._mode == "raises":
            raise RuntimeError("run fails")
        await asyncio.Event().wait()
        return None


class SyncHealthProbe(_Healthy, SyncProbe):
    """A plain probe with a health check."""


class AsyncHealthProbe(_Healthy, AsyncProbe):
    """An async probe with a health check."""


class _Captured(logging.Handler):
    """Keeps the messages of the records it handles, warnings and above."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class Probe:
    """One probe of a kind in a runtime: its runner, the moves its hooks saw,
    the messages it logged, and its Chans."""

    def __init__(
        self, rt: Runtime, kind: Kind, mode: str, health: bool, test: str
    ) -> None:
        self.captured = _Captured()
        lg = Logger(name=f"kinds/{test}")
        lg.addHandler(self.captured)
        self.told: Chan[str] = Chan(1, process=True)
        self.go: Chan[bool] = Chan(1, process=True)
        cls = _probe_class(kind, health)
        self.moves: list[tuple[State, State]] = []
        self.runner: Runner = rt._spawn(
            cls(lg, mode, self.told, self.go),
            kind.isolate,
            None,
            None,
            (lambda _name, old, new: self.moves.append((old, new)),),
        )

    def ends_with(self, moves: list[tuple[State, State]]) -> None:
        """Wait until the runner has made exactly *moves*, its hooks told."""
        assert wait_until(lambda: self.moves == moves, DUE), self.moves


def _probe_class(kind: Kind, health: bool) -> type[Service]:
    """The probe class for *kind*, with a health check if *health*."""
    if kind.is_async:
        return AsyncHealthProbe if health else AsyncProbe
    return SyncHealthProbe if health else SyncProbe


@pytest.fixture(params=KINDS, ids=lambda k: k.name)
def kind(request: pytest.FixtureRequest) -> Kind:
    return request.param


@pytest.fixture
def probe(rt: Runtime, kind: Kind, request: pytest.FixtureRequest) -> Any:
    """Makes the test's probe: probe(mode, health=False)."""

    def make(mode: str, health: bool = False) -> Probe:
        return Probe(rt, kind, mode, health, request.node.name)

    return make


class TestSameRulesForEveryKind:
    def test_a_run_that_returns_is_done_with_its_result(self, probe: Any) -> None:
        p = probe("returns")
        assert p.runner.result(timeout=DUE) == 42
        p.ends_with([*UP, (RUNNING, State.DONE)])
        assert p.captured.messages == []

    def test_a_run_that_raises_fails_logged(self, probe: Any) -> None:
        p = probe("raises")
        with pytest.raises(RuntimeError, match="run fails"):
            p.runner.result(timeout=DUE)
        p.ends_with([*UP, (RUNNING, State.FAILED)])
        assert p.captured.messages == ["service failed"]

    def test_a_failed_setup_fails_the_start_logged(
        self, rt: Runtime, probe: Any
    ) -> None:
        p = probe("setup-fails")
        with pytest.raises(SetupError, match="no setup"):
            rt.ready(p.runner, timeout=DUE)
        with pytest.raises(SetupError):
            p.runner.result(timeout=DUE)
        p.ends_with([(CREATED, State.FAILED)])
        assert p.captured.messages == ["service failed to start"]

    def test_the_health_check_gates_running(self, rt: Runtime, probe: Any) -> None:
        p = probe("parks", health=True)
        assert wait_until(lambda: p.runner.state == STARTING, DUE)
        with pytest.raises(HealthTimeoutError):
            rt.ready(p.runner, timeout=0)
        p.go.send(True, timeout=DUE)
        rt.ready(p.runner, timeout=DUE)
        p.ends_with(UP)  # hooks are told after the move: before the stop's
        rt.stop_service(p.runner, timeout=DUE)
        with pytest.raises(StoppedError):
            p.runner.result(timeout=DUE)
        p.ends_with([*UP, *STOPS])
        assert p.captured.messages == []

    def test_a_health_check_that_raises_fails_the_start_logged(
        self, rt: Runtime, probe: Any
    ) -> None:
        p = probe("health-raises", health=True)
        with pytest.raises(RunError, match="no health"):
            rt.ready(p.runner, timeout=DUE)
        p.ends_with([*SET_UP, (STARTING, State.FAILED)])
        assert p.captured.messages == ["service health check failed"]

    def test_a_stop_while_running_stops_it(self, rt: Runtime, probe: Any) -> None:
        p = probe("parks")
        rt.ready(p.runner, timeout=DUE)
        rt.stop_service(p.runner, timeout=DUE)
        with pytest.raises(StoppedError):
            p.runner.result(timeout=DUE)
        p.ends_with([*UP, *STOPS])
        assert p.captured.messages == []

    def test_a_stop_during_setup_stops_it_before_its_run(
        self, rt: Runtime, probe: Any
    ) -> None:
        p = probe("setup-parks")
        assert p.told.recv(timeout=DUE) == "in setup"
        rt.stop_service(p.runner, timeout=DUE)
        with pytest.raises(StoppedError):
            p.runner.result(timeout=DUE)
        p.ends_with([*SET_UP, (STARTING, STOPPING), (STOPPING, STOPPED)])
        assert p.captured.messages == []
