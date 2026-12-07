# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The health monitor's probing, on a fake clock: what it reports, when it
probes again, and what it drops."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ChanClosedError, StopToken
from appinfra.service import HealthCheckError, HealthConfig, Service
from appinfra.service.facts import new_facts
from appinfra.service.messages import Call, Op
from appinfra.service.monitor import Monitor, Watch, Watching
from appinfra.service.state import State

INTERVAL = 0.5


class Clock:
    """A clock that moves only when told to."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class Probed(Service):
    """Its health check answers from *answers* in turn, each call counted."""

    def __init__(self, *answers: bool | BaseException) -> None:
        self._lg = MagicMock()
        self._answers: Iterator[bool | BaseException] = iter(answers)
        self.probes = 0
        self.stopping = StopToken()

    @property
    def name(self) -> str:
        return "probed"

    def is_healthy(self) -> bool:
        self.probes += 1
        answer = next(self._answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def run(self) -> None:
        """Never run here."""


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def monitor(clock: Clock) -> Monitor:
    return Monitor(MagicMock(), MagicMock(), INTERVAL, clock)


def watch_of(service: Service, key: int, inbox: MagicMock) -> Watch:
    """A watch of *service*'s current run, as monitor.watch() makes it."""
    watching = Watching(service.stopping.child())
    facts = new_facts(key, service.name)
    return Watch(service, facts, inbox, service.stopping, watching)


def healthy(watched: Watch) -> bool:
    """True if the run's fact says it is healthy."""
    fact = watched.facts.healthy
    return fact.is_settled() and fact.wait(0).state == State.RUNNING


# What the manager is told as a run is found healthy: nothing but to look
WOKEN = [(Op.CHANGED, ())]


def reports(inbox: MagicMock) -> list[tuple[Op, tuple[object, ...]]]:
    """What was told on *inbox*: each op and its arguments."""
    calls: list[Call] = [c.args[0] for c in inbox.send.call_args_list]
    return [(call.op, call.args) for call in calls]


class TestProbing:
    def test_a_healthy_service_has_its_fact_settled_once(self, monitor):
        """And the manager woken, told nothing."""
        service, inbox = Probed(True), MagicMock()
        watched = watch_of(service, 7, inbox)
        monitor.take(watched)
        monitor.probe_due()
        monitor.probe_due()
        assert healthy(watched) and reports(inbox) == WOKEN
        assert service.probes == 1
        assert monitor.wait_time() is None  # nothing left to probe

    def test_one_not_healthy_yet_is_probed_again_after_the_interval(
        self, monitor, clock
    ):
        service, inbox = Probed(False, True), MagicMock()
        watched = watch_of(service, 7, inbox)
        monitor.take(watched)
        monitor.probe_due()
        assert monitor.wait_time() == INTERVAL
        clock.now += INTERVAL / 2
        monitor.probe_due()
        assert service.probes == 1 and not healthy(watched)  # not due yet
        clock.now += INTERVAL / 2
        monitor.probe_due()
        assert service.probes == 2
        assert healthy(watched) and reports(inbox) == WOKEN

    @pytest.mark.parametrize(
        "error", [RuntimeError("probe down"), asyncio.CancelledError(), SystemExit(1)]
    )
    def test_a_check_that_raises_stops_the_service_for_its_run_to_read(
        self, monitor, error
    ):
        """The run fails with it, and its healthy fact says so before it has
        ended, as the manager is told. The monitor goes on, whatever it is."""
        service, inbox = Probed(error), MagicMock()
        watched = watch_of(service, 7, inbox)
        as_told: list[tuple[BaseException | None, bool]] = []
        inbox.send.side_effect = lambda *args, **kwargs: as_told.append(
            (watched.watching.error, service.stopping.is_set())
        )
        monitor.take(watched)
        monitor.probe_due()
        # By the time the manager is told: a run ending meanwhile fails with it
        assert as_told == [(error, True)]
        fact = watched.facts.healthy.wait(0)
        assert reports(inbox) == [(Op.CHECK_FAILED, (7, fact.error))]
        assert fact.state == State.STOPPING and monitor.wait_time() is None
        assert isinstance(fact.error, HealthCheckError)
        assert fact.error.__cause__ is error

    def test_a_stopping_service_is_dropped_unprobed(self, monitor):
        service, inbox = Probed(True), MagicMock()
        service.stopping.stop()
        monitor.take(watch_of(service, 7, inbox))
        monitor.probe_due()
        assert service.probes == 0 and reports(inbox) == []
        assert monitor.wait_time() is None

    def test_a_run_that_is_over_is_probed_no_more(self, monitor, clock):
        service, inbox = Probed(False, True), MagicMock()
        watched = watch_of(service, 7, inbox)
        monitor.take(watched)
        monitor.probe_due()
        watched.watching.over.stop()
        clock.now += INTERVAL
        monitor.probe_due()
        assert service.probes == 1 and reports(inbox) == []
        assert not service.stopping.is_set()
        assert monitor.wait_time() is None

    def test_a_later_run_of_the_object_has_its_own_schedule(self, monitor, clock):
        """The earlier run's entry is skipped: one probe per interval."""
        service, inbox = Probed(False, False, False, True), MagicMock()
        first = watch_of(service, 7, inbox)
        monitor.take(first)
        monitor.probe_due()  # probe 1; the next due at +INTERVAL
        first.watching.over.stop()
        clock.now += INTERVAL / 2
        service.stopping = StopToken()
        monitor.take(watch_of(service, 8, inbox))
        monitor.probe_due()  # probe 2, at once
        clock.now += INTERVAL / 2
        monitor.probe_due()  # the first run's entry comes due: skipped
        assert service.probes == 2
        clock.now += INTERVAL / 2
        monitor.probe_due()
        assert service.probes == 3

    def test_a_check_failing_after_its_run_ended_stops_no_later_run(self, monitor):
        """The check was under way as the run ended and the object ran again."""
        service, inbox = Probed(), MagicMock()
        watched = watch_of(service, 7, inbox)
        later = StopToken()

        def raises_late() -> bool:
            watched.watching.over.stop()
            service.stopping = later
            raise RuntimeError("late")

        service.is_healthy = raises_late  # type: ignore[method-assign]
        monitor.take(watched)
        monitor.probe_due()
        assert not later.is_set() and reports(inbox) == []
        assert watched.watching.error is None

    @pytest.mark.parametrize("how", ["ended", "stopped"])
    def test_a_check_passing_after_its_run_is_over_settles_nothing(self, monitor, how):
        """The check was under way as the run ended, or was told to stop: the
        service is not up, and what depends on it does not start."""
        service, inbox = Probed(), MagicMock()
        watched = watch_of(service, 7, inbox)
        token = watched.watching.over if how == "ended" else service.stopping

        def passes_late() -> bool:
            token.stop()
            return True

        service.is_healthy = passes_late  # type: ignore[method-assign]
        monitor.take(watched)
        monitor.probe_due()
        assert not watched.facts.healthy.is_settled() and reports(inbox) == []
        assert monitor.wait_time() is None

    def test_slow_checks_are_probed_once_per_call(self, monitor, clock):
        """Each is due again by the time the other took: the call returns all
        the same, so the monitor gets to its new watches."""
        probes: list[float] = []

        def slow() -> bool:
            probes.append(clock.now)
            clock.now += 2 * INTERVAL
            return len(probes) > 10  # ends a call that would never return

        for key in (1, 2):
            service = Probed()
            service.is_healthy = slow  # type: ignore[method-assign]
            monitor.take(watch_of(service, key, MagicMock()))
        monitor.probe_due()
        assert len(probes) == 2 and monitor.wait_time() == 0.0

    def test_each_service_has_its_own_schedule(self, monitor, clock):
        """One not healthy yet holds no other back."""
        slow, fast = Probed(False, False, True), Probed(True)
        slow_inbox, fast_inbox = MagicMock(), MagicMock()
        monitor.take(watch_of(slow, 1, slow_inbox))
        monitor.probe_due()
        clock.now += INTERVAL / 2
        monitor.take(watch_of(fast, 2, fast_inbox))  # probed at once
        monitor.probe_due()
        assert reports(fast_inbox) == WOKEN
        assert slow.probes == 1


class TestWakeUps:
    def test_a_closed_inbox_drops_the_service(self, monitor):
        """The services have closed: the wake-up is dropped, nothing raised."""
        service, inbox = Probed(True), MagicMock()
        inbox.send.side_effect = ChanClosedError("closed")
        monitor.take(watch_of(service, 7, inbox))
        monitor.probe_due()
        assert monitor.wait_time() is None

    def test_a_wake_up_that_fails_is_logged_and_the_monitor_goes_on(self, clock):
        lg = MagicMock()
        monitor = Monitor(lg, MagicMock(), INTERVAL, clock)
        broken, inbox = MagicMock(), MagicMock()
        broken.send.side_effect = ValueError("cannot send")
        monitor.take(watch_of(Probed(True), 1, broken))
        monitor.take(watch_of(Probed(True), 2, inbox))
        monitor.probe_due()
        assert reports(inbox) == WOKEN
        assert lg.warning.call_args.args[0] == "service health report failed"


class TestConfig:
    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [({"tasks": 0}, "tasks"), ({"interval": 0.0}, "interval")],
    )
    def test_a_config_that_cannot_work_is_refused(self, kwargs, match):
        with pytest.raises(ValueError, match=match):
            HealthConfig(**kwargs)
