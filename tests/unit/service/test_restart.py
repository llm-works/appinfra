# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""RestartPolicy, and the restarts a Services' manager makes, on a fake clock."""

from __future__ import annotations

from typing import Any

import pytest

from appinfra.runtime import ChanReply, StoppedError, TaskDone, TaskLostError
from appinfra.service import DependencyError, RestartPolicy
from appinfra.service.book import Book
from appinfra.service.messages import Current
from tests.helpers.book import FakeScope, ready, spawn

ONCE = RestartPolicy(delay=1.0, max_restarts=1)


def fail(scope: FakeScope, task_id: int, error: BaseException | None) -> TaskDone:
    """*task_id*'s task has ended with *error*: its end, as the manager gets it."""
    del scope.tasks[task_id]
    return TaskDone(task_id, "svc", None, error)


def lookup(book: Book, after: int | None = None) -> ChanReply[Any]:
    reply: ChanReply[Any] = ChanReply()
    book.current(Current("svc", after, reply))
    return reply


class TestPolicy:
    def test_the_delay_grows_by_the_backoff_up_to_max_delay(self) -> None:
        policy = RestartPolicy(delay=1.0, backoff=2.0, max_delay=5.0)
        assert [policy.delay_of(n) for n in range(1, 5)] == [1.0, 2.0, 4.0, 5.0]

    @pytest.mark.parametrize(
        "fields",
        [
            {"on": "never"},
            {"max_restarts": -1},
            {"delay": -1.0},
            {"backoff": 0.5},
            {"window": 0.0},
            {"delay": 2.0, "max_delay": 1.0},
        ],
    )
    def test_an_invalid_policy_is_refused(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            RestartPolicy(**fields)


class TestRestart:
    def test_a_failed_run_runs_again_under_its_name_after_the_delay(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.ended(fail(scope, 1, RuntimeError("crash")))
        assert book.expire(0.0) == 1.0  # timed, not spawned yet
        assert scope.respawned == []
        book.expire(1.0)
        ((task_id, run),) = scope.respawned
        assert run.let_go
        assert lookup(book).wait(0) is scope.tasks[task_id]

    @pytest.mark.parametrize(
        ("error", "on", "restarted"),
        [
            (None, "failure", False),
            (None, "always", True),
            (StoppedError(), "always", False),
            (TaskLostError("lost"), "always", False),
        ],
    )
    def test_which_ends_restart(
        self,
        book: Book,
        scope: FakeScope,
        error: BaseException | None,
        on: Any,
        restarted: bool,
    ) -> None:
        spawn(book, scope, 1, restart=RestartPolicy(on=on, delay=0.0))
        book.ended(fail(scope, 1, error))
        book.expire(0.0)
        assert bool(scope.respawned) is restarted

    def test_a_run_not_ready_in_time_is_restarted(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.expire(10.0)  # past its start deadline: stopped
        scope.tasks[1].cancel.assert_called_once()
        book.ended(fail(scope, 1, StoppedError()))
        assert book.expire(11.0) == 12.0
        book.expire(12.0)
        assert len(scope.respawned) == 1

    def test_restarts_in_a_row_stop_at_the_limit(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        book.expire(1.0)
        ((task_id, _),) = scope.respawned
        book.ended(fail(scope, task_id, RuntimeError()))  # never ready
        book.expire(2.0)
        assert book.expire(100.0) is None
        assert len(scope.respawned) == 1
        assert lookup(book).wait(0) is None

    def test_a_ready_run_counts_again_from_zero(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        book.expire(1.0)
        task_id, run = scope.respawned[0]
        ready(book, task_id, run)
        book.ended(fail(scope, task_id, RuntimeError()))
        book.expire(2.0)
        book.expire(3.0)
        assert len(scope.respawned) == 2

    def test_a_window_counts_the_restarts_within_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        policy = RestartPolicy(delay=0.0, max_restarts=1, window=10.0)
        spawn(book, scope, 1, restart=policy)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        task_id, run = scope.respawned[0]
        ready(book, task_id, run)  # no reset: the window counts
        book.ended(fail(scope, task_id, RuntimeError()))
        book.expire(5.0)
        assert len(scope.respawned) == 1  # refused: one within 10 s already
        spawn(book, scope, 2, restart=policy)
        book.ended(fail(scope, 2, RuntimeError()))
        book.expire(20.0)
        assert len(scope.respawned) == 2  # the first has left the window


class TestDependents:
    def test_those_waiting_wait_through_a_restart(
        self, book: Book, scope: FakeScope
    ) -> None:
        db = spawn(book, scope, 1, name="svc", restart=ONCE)
        api = spawn(book, scope, 2, name="api", depends_on=("svc",))
        book.ended(fail(scope, 1, RuntimeError()))
        assert api.refusal is None and not api.let_go
        book.expire(0.0)
        book.expire(1.0)
        task_id, run = scope.respawned[0]
        ready(book, task_id, run)
        assert api.let_go
        assert db.refusal is None

    def test_those_waiting_fail_once_no_restart_is_left(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="svc", restart=RestartPolicy(max_restarts=1))
        api = spawn(book, scope, 2, name="api", depends_on=("svc",))
        book.stop()  # nothing restarts from now on
        book.ended(fail(scope, 1, RuntimeError()))
        assert isinstance(api.refusal, DependencyError)


class TestLookup:
    def test_the_run_after_one_comes_once_it_is_restarted(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        assert lookup(book).wait(0) is scope.tasks[1]
        waiting = lookup(book, after=1)
        with pytest.raises(TimeoutError):
            waiting.wait(0)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        book.expire(1.0)
        assert waiting.wait(0) is scope.tasks[scope.respawned[0][0]]

    def test_none_follows_a_run_that_is_not_restarted(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        waiting = lookup(book, after=1)
        book.ended(fail(scope, 1, RuntimeError()))
        assert waiting.wait(0) is None

    def test_the_stop_answers_those_waiting_on_a_restart(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.ended(fail(scope, 1, RuntimeError()))
        waiting = lookup(book, after=1)
        book.stop()
        assert waiting.wait(0) is None
        assert book.expire(5.0) is None and scope.respawned == []
