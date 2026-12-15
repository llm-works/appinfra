# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps: names and start deadlines, on a fake
clock; and the package's public API."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

import appinfra.service
from appinfra.runtime import Chan, ChanReply, Promise, TaskDone
from appinfra.service import DuplicateServiceError
from appinfra.service.manager import Book, Join, Readiness, TimedOut, _take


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


class Run:
    """A run that joined: its reply and its readiness."""

    def __init__(self, reply: Reply, ready: Readiness) -> None:
        self.reply, self.ready = reply, ready


@pytest.fixture
def scope() -> FakeScope:
    return FakeScope()


@pytest.fixture
def book(scope: FakeScope) -> Book:
    return Book(MagicMock(), scope, start_timeout=10.0)  # type: ignore[arg-type]


def join(
    book: Book, scope: FakeScope, task_id: int, now: float = 0.0, name: str = "svc"
) -> Run:
    """Spawn the task *task_id* in *scope*, and have it join under *name*."""
    scope.spawned(task_id)
    run = Run(Reply(), Promise())
    book.join(Join(task_id, name, run.ready, run.reply), now)  # type: ignore[arg-type]
    return run


class TestNames:
    def test_a_second_run_of_a_name_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        assert join(book, scope, 1).reply.outcome is None
        refused = join(book, scope, 2)
        assert isinstance(refused.reply.outcome, DuplicateServiceError)
        scope.tasks[1].cancel.assert_not_called()

    def test_a_name_is_free_once_its_task_ended(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        del scope.tasks[1]  # ended; its TaskDone not yet taken
        assert join(book, scope, 2).reply.outcome is None
        book.ended(TaskDone(1, "svc", None, None))  # late: the name stays 2's
        refused = join(book, scope, 3).reply.outcome
        assert isinstance(refused, DuplicateServiceError)

    def test_a_refused_run_ending_frees_not_the_name(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        join(book, scope, 2)
        book.ended(scope.end(2))
        refused = join(book, scope, 3).reply.outcome
        assert isinstance(refused, DuplicateServiceError)

    def test_a_lost_task_s_second_end_is_ignored(
        self, book: Book, scope: FakeScope
    ) -> None:
        join(book, scope, 1)
        del scope.tasks[1]
        book.ended(TaskDone(1, "svc", None, None, overdue=1.0))
        scope.spawned(1)  # as if alive: the name is still held
        refused = join(book, scope, 2).reply.outcome
        assert isinstance(refused, DuplicateServiceError)


class TestDeadline:
    def test_one_not_ready_by_its_deadline_is_stopped(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = join(book, scope, 1, now=100.0)
        assert book.expire(109.9) == 110.0
        scope.tasks[1].cancel.assert_not_called()
        assert book.expire(110.0) is None
        assert run.ready.wait(0) == TimedOut(10.0)  # the start timeout it missed
        scope.tasks[1].cancel.assert_called_once()

    def test_one_ready_in_time_runs_on(self, book: Book, scope: FakeScope) -> None:
        run = join(book, scope, 1, now=100.0)
        run.ready.settle(None)
        assert book.expire(110.0) is None
        assert run.ready.wait(0) is None
        scope.tasks[1].cancel.assert_not_called()

    def test_a_ready_as_the_deadline_passes_wins(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Settled by its worker between the manager's look and its own settle
        run = join(book, scope, 1, now=100.0)
        run.ready.settle(None)
        book._expire(1, run.ready)
        assert run.ready.wait(0) is None
        scope.tasks[1].cancel.assert_not_called()

    def test_a_ready_after_the_deadline_is_ignored(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = join(book, scope, 1, now=100.0)
        book.expire(110.0)
        run.ready.settle(None)  # announced as its stop came
        assert run.ready.wait(0) == TimedOut(10.0)

    def test_an_ended_run_is_not_stopped(self, book: Book, scope: FakeScope) -> None:
        run = join(book, scope, 1, now=100.0)
        book.ended(scope.end(1))
        assert book.expire(110.0) is None
        assert not run.ready.is_settled()

    def test_a_run_ended_before_its_end_is_taken_is_not_timed_out(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = join(book, scope, 1, now=100.0)
        scope.end(1)  # ended in time; its TaskDone not taken yet
        assert book.expire(110.0) is None
        assert not run.ready.is_settled()  # its end tells why it was not ready
        book._lg.warning.assert_not_called()  # type: ignore[attr-defined]

    def test_deadlines_come_in_order(self, book: Book, scope: FakeScope) -> None:
        join(book, scope, 1, now=100.0)
        book.ended(scope.end(1))
        join(book, scope, 2, now=105.0, name="other")
        assert book.expire(100.0) == 115.0  # the ended run's is dropped


class TestLoop:
    def test_a_join_buffered_before_its_task_s_end_is_taken_first(
        self, book: Book, scope: FakeScope
    ) -> None:
        # A task cancelled while its Join waits for the reply: the Join is
        # buffered, then the task ends and its TaskDone comes on the ends
        joins: Chan[Join] = Chan(None)
        scope.spawned(1)
        joins.send(Join(1, "svc", Promise(), ChanReply()))
        _take(book, scope.end(1), joins, 0.0)  # the end, chosen first by select
        assert join(book, scope, 2).reply.outcome is None  # the name is free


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
