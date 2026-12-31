# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for appinfra.stop: the plain stop, and the waits that take one."""

import threading
from unittest.mock import Mock

import pytest

import appinfra
from appinfra.runtime import StoppedError as RuntimeStoppedError
from appinfra.runtime import StopSignal
from appinfra.stop import StopEvent, StoppedError, sleep, wait

# Seconds a wait that is to end early would take: the failure path, never waited out
LONG = 60.0


@pytest.fixture(params=[StopEvent, StopSignal])
def stop(request: pytest.FixtureRequest) -> StopEvent | StopSignal:
    """Each class that is a StopLike: the plain one, and the runtime's."""
    made: StopEvent | StopSignal = request.param()
    return made


class TestStop:
    """What every StopLike does."""

    def test_it_is_set_for_good(self, stop):
        assert not stop.is_set()
        stop.set()
        stop.set()
        assert stop.is_set()

    def test_setting_it_wakes_each_wait_once(self, stop):
        wakes = [Mock(), Mock()]
        for wake in wakes:
            stop.on_set(wake)
        stop.set()
        stop.set()
        assert [wake.call_count for wake in wakes] == [1, 1]

    def test_one_already_set_wakes_at_once(self, stop):
        stop.set()
        wake = Mock()
        stop.on_set(wake)
        wake.assert_called_once_with()

    def test_a_wait_that_is_over_is_not_woken(self, stop):
        wake, other = Mock(), Mock()
        undo = stop.on_set(wake)
        stop.on_set(other)
        undo()
        undo()  # twice is harmless
        stop.set()
        wake.assert_not_called()
        other.assert_called_once_with()


class TestWaits:
    """wait() and sleep(), given a stop."""

    def test_one_already_set_ends_it_at_once(self, stop):
        stop.set()
        with pytest.raises(StoppedError):
            sleep(LONG, stop)

    def test_the_event_ends_a_wait(self, stop):
        event = threading.Event()
        event.set()
        assert wait(event, LONG, stop) is True

    def test_a_wait_not_stopped_runs_out(self, stop, fake_clock):
        before = fake_clock.monotonic()
        sleep(5.0, stop)
        assert fake_clock.monotonic() == before + 5.0

    def test_without_a_stop_it_sleeps(self, fake_clock):
        before = fake_clock.monotonic()
        sleep(5.0)
        assert fake_clock.monotonic() == before + 5.0


def test_what_is_public():
    """The classes also at the top level, beside the RateLimiter that takes them."""
    classes = {"StopEvent", "StopLike", "StoppedError"}
    assert set(appinfra.stop.__all__) == classes | {"sleep", "wait"}
    assert classes <= set(appinfra.__all__)
    for name in classes:
        assert getattr(appinfra, name) is getattr(appinfra.stop, name)


def test_the_runtime_raises_the_same_error():
    """A task ended by it has stopped, not failed, whatever wait raised it."""
    assert RuntimeStoppedError is StoppedError
