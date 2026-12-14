# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps: names and start deadlines, on a fake clock;
and the package's public API."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import appinfra.service
from appinfra.service import DuplicateServiceError, NotReadyError, StartTimeoutError
from appinfra.service.services import _Book


class Readiness:
    """A Promise as the manager uses it: the first outcome stands."""

    def __init__(self) -> None:
        self.outcome: BaseException | None = None
        self.settled = False

    def settle(self) -> None:
        if not self.settled:
            self.settled = True

    def fail(self, error: BaseException) -> None:
        if not self.settled:
            self.settled, self.outcome = True, error

    def wait(self, timeout: float) -> None:
        if self.outcome is not None:
            raise self.outcome


def task(task_id: int, name: str = "svc") -> MagicMock:
    handle = MagicMock(id=task_id)
    handle.name = name
    handle._readiness = Readiness()
    handle._readiness_of.return_value = handle._readiness
    return handle


@pytest.fixture
def book() -> _Book:
    return _Book(MagicMock(), start_timeout=10.0)


class TestDeadline:
    def test_one_not_ready_by_its_deadline_is_stopped(self, book: _Book) -> None:
        svc = task(1)
        book.spawned(svc, at=100.0)
        assert book.next_due() == 110.0
        book.expire(109.9)
        svc.cancel.assert_not_called()
        book.expire(110.0)
        assert isinstance(svc._readiness.outcome, StartTimeoutError)
        svc.cancel.assert_called_once()
        assert book.next_due() is None

    def test_one_ready_in_time_runs_on(self, book: _Book) -> None:
        svc = task(1)
        book.spawned(svc, at=100.0)
        svc._readiness.settle()
        book.expire(110.0)
        svc.cancel.assert_not_called()

    def test_one_ended_meanwhile_is_left_alone(self, book: _Book) -> None:
        svc = task(1)
        book.spawned(svc, at=100.0)
        book.ended(1)
        book.expire(110.0)
        svc.cancel.assert_not_called()
        assert isinstance(svc._readiness.outcome, NotReadyError)


class TestNames:
    def test_a_second_service_of_a_name_is_stopped(self, book: _Book) -> None:
        first, second = task(1), task(2)
        book.spawned(first, at=0.0)
        book.spawned(second, at=0.0)
        assert isinstance(second._readiness.outcome, DuplicateServiceError)
        second.cancel.assert_called_once()
        first.cancel.assert_not_called()

    def test_a_name_is_free_once_its_service_ended(self, book: _Book) -> None:
        book.spawned(task(1), at=0.0)
        book.ended(1)
        again = task(2)
        book.spawned(again, at=0.0)
        again.cancel.assert_not_called()

    def test_one_ended_frees_its_name_before_its_end_is_heard(
        self, book: _Book
    ) -> None:
        first = task(1)
        book.spawned(first, at=0.0)
        first.alive.return_value = False
        successor = task(2)
        book.spawned(successor, at=0.0)
        successor.cancel.assert_not_called()
        book.ended(1)  # heard late: the name stays the successor's
        third = task(3)
        book.spawned(third, at=0.0)
        assert isinstance(third._readiness.outcome, DuplicateServiceError)

    def test_a_duplicate_ending_frees_not_the_name(self, book: _Book) -> None:
        book.spawned(task(1), at=0.0)
        book.spawned(task(2), at=0.0)
        book.ended(2)
        third = task(3)
        book.spawned(third, at=0.0)
        assert isinstance(third._readiness.outcome, DuplicateServiceError)

    def test_an_end_heard_before_its_spawn_takes_no_name(self, book: _Book) -> None:
        book.ended(1)
        early = task(1)
        book.spawned(early, at=0.0)
        assert isinstance(early._readiness.outcome, NotReadyError)
        assert book.next_due() is None
        book.spawned(task(2), at=0.0)  # the name is free
        assert book.next_due() == 10.0


def test_the_package_exports_its_api() -> None:
    """A name added here is added to the API on purpose."""
    assert sorted(appinfra.service.__all__) == [
        "AsyncService",
        "Config",
        "DuplicateServiceError",
        "Error",
        "NotReadyError",
        "ScheduledService",
        "Service",
        "ServiceTask",
        "Services",
        "SetupError",
        "StartTimeoutError",
    ]
