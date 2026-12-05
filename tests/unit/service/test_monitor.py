# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The health monitor's probing, on a fake clock: what it reports, when it
probes again, and what it drops."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ChanClosedError, StopToken
from appinfra.service import HealthConfig, Service
from appinfra.service.messages import Call, Op
from appinfra.service.monitor import Monitor, Unwatch, Watch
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

    def __init__(self, *answers: bool | Exception) -> None:
        self._lg = MagicMock()
        self._answers: Iterator[bool | Exception] = iter(answers)
        self.probes = 0
        self.stopping = StopToken()

    @property
    def name(self) -> str:
        return "probed"

    def is_healthy(self) -> bool:
        self.probes += 1
        answer = next(self._answers)
        if isinstance(answer, Exception):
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


def reports(inbox: MagicMock) -> list[tuple[Op, tuple[object, ...]]]:
    """What was told on *inbox*: each op and its arguments."""
    calls: list[Call] = [c.args[0] for c in inbox.send.call_args_list]
    return [(call.op, call.args) for call in calls]


class TestProbing:
    def test_a_healthy_service_is_reported_running_once(self, monitor):
        service, inbox = Probed(True), MagicMock()
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()
        monitor.probe_due()
        assert reports(inbox) == [(Op.MOVED, (7, State.RUNNING))]
        assert service.probes == 1
        assert monitor.wait_time() is None  # nothing left to probe

    def test_one_not_healthy_yet_is_probed_again_after_the_interval(
        self, monitor, clock
    ):
        service, inbox = Probed(False, True), MagicMock()
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()
        assert monitor.wait_time() == INTERVAL
        clock.now += INTERVAL / 2
        monitor.probe_due()
        assert service.probes == 1  # not due yet
        clock.now += INTERVAL / 2
        monitor.probe_due()
        assert service.probes == 2
        assert reports(inbox) == [(Op.MOVED, (7, State.RUNNING))]

    def test_a_check_that_raises_reports_it_and_stops_the_service(self, monitor):
        error = RuntimeError("probe down")
        service, inbox = Probed(error), MagicMock()
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()
        assert reports(inbox) == [(Op.UNHEALTHY, (7, error))]
        assert service.stopping.is_set()
        assert monitor.wait_time() is None

    def test_a_stopping_service_is_dropped_unprobed(self, monitor):
        service, inbox = Probed(True), MagicMock()
        service.stopping.stop()
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()
        assert service.probes == 0 and reports(inbox) == []
        assert monitor.wait_time() is None

    def test_an_unwatched_service_is_probed_no_more(self, monitor, clock):
        service, inbox = Probed(False, True), MagicMock()
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()
        monitor.take(Unwatch(service))
        clock.now += INTERVAL
        monitor.probe_due()
        assert service.probes == 1 and reports(inbox) == []

    def test_one_watched_again_keeps_one_schedule(self, monitor, clock):
        """An entry its unwatch left behind is skipped: one probe per interval."""
        service, inbox = Probed(False, False, False, True), MagicMock()
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()  # probe 1; the next due at +INTERVAL
        monitor.take(Unwatch(service))
        clock.now += INTERVAL / 2
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()  # probe 2, at once
        clock.now += INTERVAL / 2
        monitor.probe_due()  # the stale entry comes due: skipped
        assert service.probes == 2
        clock.now += INTERVAL / 2
        monitor.probe_due()
        assert service.probes == 3

    def test_each_service_has_its_own_schedule(self, monitor, clock):
        """One not healthy yet holds no other back."""
        slow, fast = Probed(False, False, True), Probed(True)
        slow_inbox, fast_inbox = MagicMock(), MagicMock()
        monitor.take(Watch(slow, 1, slow_inbox))
        monitor.probe_due()
        clock.now += INTERVAL / 2
        monitor.take(Watch(fast, 2, fast_inbox))  # probed at once
        monitor.probe_due()
        assert reports(fast_inbox) == [(Op.MOVED, (2, State.RUNNING))]
        assert slow.probes == 1


class TestReports:
    def test_a_closed_inbox_drops_the_service(self, monitor):
        """The services have closed: the report is dropped, nothing raised."""
        service, inbox = Probed(True), MagicMock()
        inbox.send.side_effect = ChanClosedError("closed")
        monitor.take(Watch(service, 7, inbox))
        monitor.probe_due()
        assert monitor.wait_time() is None

    def test_a_report_that_fails_is_logged_and_the_monitor_goes_on(self, clock):
        lg = MagicMock()
        monitor = Monitor(lg, MagicMock(), INTERVAL, clock)
        broken, inbox = MagicMock(), MagicMock()
        broken.send.side_effect = ValueError("cannot send")
        monitor.take(Watch(Probed(True), 1, broken))
        monitor.take(Watch(Probed(True), 2, inbox))
        monitor.probe_due()
        assert reports(inbox) == [(Op.MOVED, (2, State.RUNNING))]
        assert lg.warning.call_args.args[0] == "service health report failed"


class TestConfig:
    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [({"tasks": 0}, "tasks"), ({"interval": 0.0}, "interval")],
    )
    def test_a_config_that_cannot_work_is_refused(self, kwargs, match):
        with pytest.raises(ValueError, match=match):
            HealthConfig(**kwargs)
