# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for the Runner record, its state machine and hooks, and the
Restarter's backoff."""

from unittest.mock import MagicMock

import pytest

from appinfra.service import (
    AsyncService,
    InvalidTransitionError,
    Restarter,
    RestartPolicy,
    Runner,
    Runtime,
    ScheduledService,
    State,
)
from tests.helpers.service.runner import SimpleService


class Ticker(ScheduledService):
    def __init__(self) -> None:
        self._lg = MagicMock()

    @property
    def name(self) -> str:
        return "ticker"

    def tick(self) -> None:
        raise AssertionError("never run by these tests")


class Idle(AsyncService):
    def __init__(self) -> None:
        self._lg = MagicMock()

    @property
    def name(self) -> str:
        return "idle"

    async def run(self) -> None:
        raise AssertionError("never run by these tests")


class TickAndAwait(ScheduledService, AsyncService):
    """A scheduled service that is also an async one."""

    def __init__(self) -> None:
        self._lg = MagicMock()

    @property
    def name(self) -> str:
        return "both"

    def tick(self) -> None:
        raise AssertionError("never run by these tests")


class TestRunnerAccepts:
    """Which services a Runner accepts."""

    def test_what_is_not_a_service_is_refused(self):
        with pytest.raises(TypeError, match="must be a Service"):
            Runner(object())

    def test_scheduled_and_async_at_once_is_refused(self):
        with pytest.raises(
            TypeError, match="both a ScheduledService and an AsyncService"
        ):
            Runner(TickAndAwait())

    @pytest.mark.parametrize("service_cls", [SimpleService, Ticker, Idle])
    def test_every_kind_is_taken(self, service_cls: type):
        assert Runner(service_cls()).service is not None

    def test_a_scheduled_service_overriding_run_is_refused(self):
        """Its run() is the tick loop: an override would replace it, and its
        ticks would stop. tick(), setup() and teardown() are for overriding."""

        class Looping(Ticker):
            def run(self) -> None:
                pass

        with pytest.raises(TypeError, match="override tick"):
            Runner(Looping())
        Runner(Ticker())  # tick() alone is fine


class TestRunner:
    """The Runner record: its state machine and hooks."""

    def test_a_move_transitions_allow_is_made(self):
        runner = Runner(SimpleService())
        runner._move(State.INITD)  # Private: the Runtime's
        assert runner.state == State.INITD

    def test_a_move_transitions_forbid_raises(self):
        runner = Runner(SimpleService())
        with pytest.raises(InvalidTransitionError):
            runner._move(State.RUNNING)
        assert runner.state == State.CREATED

    @pytest.mark.parametrize("end", [State.STOPPED, State.FAILED, State.DONE])
    def test_a_runner_that_ended_moves_no_more(self, end: State):
        """A restart is a new runner: one that ended is never started again."""
        runner = Runner(SimpleService())
        runner._set(end, final=True)  # Private: the Runtime's
        with pytest.raises(InvalidTransitionError):
            runner._move(State.INITD)
        assert runner.state == end

    def test_hooks_see_each_move_and_a_failing_one_is_logged(self):
        svc = SimpleService()
        svc._lg = MagicMock()
        runner = Runner(svc)
        seen: list[tuple[State, State]] = []

        def fails(_name: str, _old: State, _new: State) -> None:
            raise RuntimeError("hook fails")

        runner.on_state_change(fails)
        runner.on_state_change(lambda _n, old, new: seen.append((old, new)))
        runner._move(State.INITD)

        assert seen == [(State.CREATED, State.INITD)]
        svc._lg.warning.assert_called_once()

    def test_a_runner_of_the_runtime_has_no_parent_and_no_children(self):
        runner = Runner(SimpleService())
        assert runner.parent is None
        assert runner.children == ()

    def test_result_of_a_runner_never_spawned_is_refused(self):
        with pytest.raises(RuntimeError, match="never spawned"):
            Runner(SimpleService()).result(timeout=0)


class TestRestarterBackoff:
    def test_each_attempt_waits_longer_up_to_the_cap(self):
        policy = RestartPolicy(backoff=1.0, backoff_multiplier=2.0, max_backoff=5.0)
        restarter = Restarter(MagicMock(spec=Runtime, _root=MagicMock()), policy)
        assert [restarter._delay(n) for n in range(4)] == [1.0, 2.0, 4.0, 5.0]

    def test_a_wait_past_float_range_is_the_cap(self):
        """With many attempts allowed, the multiplied wait overflows: the cap
        holds instead."""
        policy = RestartPolicy(backoff_multiplier=10.0, max_backoff=60.0)
        restarter = Restarter(MagicMock(spec=Runtime, _root=MagicMock()), policy)
        assert restarter._delay(10_000) == 60.0
