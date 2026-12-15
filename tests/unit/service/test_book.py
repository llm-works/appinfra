# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps: names, readiness and start deadlines, on a
fake clock; and the package's public API."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

import appinfra.service
from appinfra.runtime import Chan, ChanReply, TaskDone
from appinfra.service import DuplicateServiceError, StartTimeoutError
from appinfra.service.manager import Book, Join, Ready, Request, WaitReady, _take


class FakeScope:
    """A Scope as the manager reads it: task() gives the tasks still alive."""

    def __init__(self) -> None:
        self.tasks: dict[int, MagicMock] = {}

    def task(self, task_id: int) -> MagicMock | None:
        return self.tasks.get(task_id)

    def spawned(self, task_id: int) -> MagicMock:
        self.tasks[task_id] = MagicMock(id=task_id)
        return self.tasks[task_id]

    def end(self, task_id: int) -> TaskDone:
        del self.tasks[task_id]
        return TaskDone(task_id, "svc", None, None)


class Reply:
    """A ChanReply that records its answer, or its failure."""

    def __init__(self) -> None:
        self.outcome: Any = None
        self.answered = False

    def answer(self, value: Any) -> None:
        self.outcome, self.answered = value, True

    def fail(self, error: BaseException) -> None:
        self.answer(error)


@pytest.fixture
def scope() -> FakeScope:
    return FakeScope()


@pytest.fixture
def book(scope: FakeScope) -> Book:
    return Book(MagicMock(), scope, start_timeout=10.0)  # type: ignore[arg-type]


def join(book: Book, scope: FakeScope, task_id: int, now: float = 0.0) -> Reply:
    """Spawn the task *task_id* in *scope*, and have it join under "svc"."""
    scope.spawned(task_id)
    reply = Reply()
    book.join(Join(task_id, "svc", reply), now)  # type: ignore[arg-type]
    return reply


def wait(book: Book, task_id: int) -> Reply:
    reply = Reply()
    book.wait_ready(WaitReady(task_id, reply))  # type: ignore[arg-type]
    return reply


class TestNames:
    def test_a_second_run_of_a_name_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        assert join(book, scope, 1).outcome is None
        refused = join(book, scope, 2)
        assert isinstance(refused.outcome, DuplicateServiceError)
        scope.tasks[1].cancel.assert_not_called()

    def test_a_name_is_free_once_its_task_ended(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        del scope.tasks[1]  # ended; its TaskDone not yet taken
        assert join(book, scope, 2).outcome is None
        book.ended(TaskDone(1, "svc", None, None))  # late: the name stays 2's
        assert isinstance(join(book, scope, 3).outcome, DuplicateServiceError)

    def test_a_refused_run_ending_frees_not_the_name(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        join(book, scope, 2)
        book.ended(scope.end(2))
        assert isinstance(join(book, scope, 3).outcome, DuplicateServiceError)


class TestReadiness:
    def test_a_wait_is_answered_once_ready(self, book: Book, scope: FakeScope) -> None:
        join(book, scope, 1)
        waiting = wait(book, 1)
        assert not waiting.answered
        book.ready(Ready(1))
        assert waiting.outcome is True
        assert wait(book, 1).outcome is True

    def test_a_wait_before_the_join_is_kept_for_the_run(
        self, book: Book, scope: FakeScope
    ) -> None:
        scope.spawned(1)
        early = wait(book, 1)
        book.join(Join(1, "svc", Reply()), 0.0)  # type: ignore[arg-type]
        assert not early.answered
        book.ready(Ready(1))
        assert early.outcome is True

    def test_a_wait_on_a_run_that_ends_is_answered_false(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        waiting = wait(book, 1)
        book.ended(scope.end(1))
        assert waiting.outcome is False
        assert wait(book, 1).outcome is False  # asked after its end

    def test_a_wait_on_a_refused_run_is_answered_as_it_ends(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        join(book, scope, 2)
        waiting = wait(book, 2)
        assert not waiting.answered
        book.ended(scope.end(2))
        assert waiting.outcome is False

    def test_a_lost_task_s_second_end_is_ignored(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        book.ended(scope.end(1))
        assert join(book, scope, 2).outcome is None
        book.ended(TaskDone(1, "svc", None, None, overdue=1.0))
        assert isinstance(join(book, scope, 3).outcome, DuplicateServiceError)

    def test_its_close_answers_every_open_wait(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        scope.spawned(2)
        waits = wait(book, 1), wait(book, 2)
        book.close()
        assert [w.outcome for w in waits] == [False, False]


class TestDeadline:
    def test_one_not_ready_by_its_deadline_is_stopped(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1, now=100.0)
        waiting = wait(book, 1)
        assert book.expire(109.9) == 110.0
        scope.tasks[1].cancel.assert_not_called()
        assert book.expire(110.0) is None
        assert isinstance(waiting.outcome, StartTimeoutError)
        scope.tasks[1].cancel.assert_called_once()

    def test_one_ready_in_time_runs_on(self, book: Book, scope: FakeScope) -> None:
        join(book, scope, 1, now=100.0)
        book.ready(Ready(1))
        assert book.expire(110.0) is None
        scope.tasks[1].cancel.assert_not_called()

    def test_a_wait_after_the_deadline_is_told_of_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1, now=100.0)
        book.expire(110.0)
        assert isinstance(wait(book, 1).outcome, StartTimeoutError)

    def test_each_wait_after_the_deadline_gets_its_own_error(
        self, book: Book, scope: FakeScope
    ) -> None:
        # One raised by many callers would gather all their frames
        join(book, scope, 1, now=100.0)
        early = wait(book, 1)
        book.expire(110.0)
        errors = [early.outcome, wait(book, 1).outcome, wait(book, 1).outcome]
        assert all(isinstance(e, StartTimeoutError) for e in errors)
        assert len({id(e) for e in errors}) == 3

    def test_a_ready_after_the_deadline_is_ignored(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1, now=100.0)
        book.expire(110.0)
        book.ready(Ready(1))  # announced as its stop came
        assert isinstance(wait(book, 1).outcome, StartTimeoutError)

    def test_deadlines_come_in_order(self, book: Book, scope: FakeScope) -> None:
        join(book, scope, 1, now=100.0)
        book.ended(scope.end(1))
        scope.spawned(2)
        book.join(Join(2, "other", Reply()), 105.0)  # type: ignore[arg-type]
        assert book.expire(100.0) == 115.0  # the ended run's is dropped


class TestLoop:
    def test_a_join_buffered_before_its_task_s_end_is_taken_first(
        self, book: Book, scope: FakeScope
    ) -> None:
        # A task cancelled while its Join waits for the reply: the Join is
        # buffered, then the task ends and its TaskDone comes on the ends
        requests: Chan[Request] = Chan(None)
        scope.spawned(1)
        requests.send(Join(1, "svc", ChanReply()))
        waiting = wait(book, 1)  # parked: asked before the join
        _take(book, scope.end(1), requests, 0.0)  # the end, chosen first by select
        while True:  # then what the loop finds still buffered
            try:
                _take(book, requests.recv(timeout=0), requests, 0.0)
            except TimeoutError:
                break
        assert waiting.outcome is False
        assert wait(book, 1).outcome is False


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
