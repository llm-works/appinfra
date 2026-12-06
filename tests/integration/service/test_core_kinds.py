# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""One lifecycle for every kind of service: a run on a thread, a coroutine on
the loop, and a ScheduledService's ticks. On the runtime and on a Scheduler."""

from __future__ import annotations

from typing import Any

import pytest

from appinfra.runtime import Chan
from appinfra.service import State
from appinfra.service.errors import (
    HealthTimeoutError,
    NotStartedError,
    RunError,
    SetupError,
)
from tests.helpers.service.probes import (
    DUE,
    AsyncGated,
    AsyncProbe,
    AsyncSick,
    Gated,
    Probe,
    Sick,
    Ticker,
    drain,
)
from tests.helpers.wait import wait_until

KINDS = [Probe, AsyncProbe]


class Boom(BaseException):
    """Not an Exception: what a run may still raise."""


def nothing_more(log: Chan[str]) -> bool:
    """True if *log* holds no further line: every one was sent before the
    outcome the test read."""
    try:
        log.recv(timeout=0)
    except TimeoutError:
        return True
    return False


@pytest.mark.parametrize("kind", KINDS, ids=["thread", "async"])
class TestEveryKind:
    def test_a_run_that_returns_is_done_with_its_result(self, services, lg, kind):
        handle = services.spawn(kind(lg, "a", value=42))
        assert handle.result(DUE) == 42
        assert handle.state == State.DONE

    def test_a_run_that_raises_fails_and_is_torn_down(self, services, lg, log, kind):
        handle = services.spawn(kind(lg, "a", value=ValueError("boom"), steps=log))
        with pytest.raises(ValueError, match="boom"):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 3) == ["a setup", "a run", "a torn"]

    def test_a_failed_setup_fails_the_start_and_never_runs(
        self, services, lg, log, kind
    ):
        error = OSError("no disk")
        handle = services.spawn(kind(lg, "a", setup_error=error, steps=log))
        with pytest.raises(SetupError, match="a: setup failed: no disk"):
            handle.healthy(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 1) == ["a setup"]
        assert nothing_more(log)

    def test_a_stop_during_setup_stops_it_before_its_run(self, services, lg, log, kind):
        """setup() sees the stop and returns: run() is never called, and
        teardown() runs; the service leaves STOPPED."""
        handle = services.spawn(kind(lg, "a", park=True, setup_waits=True, steps=log))
        assert drain(log, 1) == ["a setup"]
        handle.stop(DUE)
        assert handle.state == State.STOPPED
        assert drain(log, 1) == ["a torn"]
        assert nothing_more(log)

    def test_a_service_in_its_setup_has_not_started(self, services, lg, log, kind):
        """Started is setup() complete: until then it is CREATED, and healthy()
        says so."""
        handle = services.spawn(kind(lg, "a", park=True, setup_waits=True, steps=log))
        assert drain(log, 1) == ["a setup"]
        assert handle.state == State.CREATED
        with pytest.raises(NotStartedError, match="a: not started"):
            handle.healthy(0)
        handle.stop(DUE)


@pytest.mark.parametrize(
    ("gated", "sick"), [(Gated, Sick), (AsyncGated, AsyncSick)], ids=["thread", "async"]
)
class TestEveryKindsHealth:
    def test_running_waits_for_the_health_check(self, services, lg, gated, sick):
        gate: Chan[Any] = Chan(None)
        handle = services.spawn(gated(lg, "a", gate))
        assert wait_until(lambda: handle.state == State.STARTING, DUE)  # it began
        with pytest.raises(HealthTimeoutError):
            handle.healthy(0)
        gate.send(True)
        assert handle.healthy(DUE) == State.RUNNING

    def test_a_health_check_that_raises_fails_it(self, services, lg, gated, sick):
        handle = services.spawn(sick(lg, "a", Chan(None)))
        with pytest.raises(RunError, match="probe down"):
            handle.healthy(DUE)
        assert handle.state == State.FAILED


class TestAsync:
    def test_a_base_exception_from_the_run_fails_it_torn_down(self, services, lg, log):
        """Not an Exception, but the run's failure all the same."""
        handle = services.spawn(AsyncProbe(lg, "a", value=Boom("down"), steps=log))
        with pytest.raises(Boom):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert drain(log, 3) == ["a setup", "a run", "a torn"]


class TestScheduled:
    def test_it_ticks_until_stopped(self, services, lg):
        ticks: Chan[int] = Chan(1)  # a tick waits for the test to take the last
        handle = services.spawn(Ticker(lg, ticks))
        assert [ticks.recv(DUE) for _ in range(3)] == [1, 2, 3]
        handle.stop(DUE)
        assert handle.state == State.STOPPED

    def test_a_tick_that_raises_fails_it_torn_down(self, services, lg, log):
        ticks: Chan[int] = Chan(None)
        handle = services.spawn(Ticker(lg, ticks, fail_at=2, steps=log))
        with pytest.raises(RuntimeError, match="tick broke"):
            handle.result(DUE)
        assert handle.state == State.FAILED
        assert ticks.recv(DUE) == 1
        assert drain(log, 1) == ["ticker torn"]
