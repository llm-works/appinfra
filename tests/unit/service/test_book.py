# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps, names and dependencies, and the order a
cancel gets from it; and the package's public API."""

from __future__ import annotations

import gc
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

import appinfra.service
from appinfra.runtime import Chan, StoppedError, TaskDone, TaskLostError, TaskState
from appinfra.service import (
    DependencyCycleError,
    DependencyError,
    DuplicateServiceError,
)
from appinfra.service.book import Book, _Run
from appinfra.service.manager import _take
from appinfra.service.messages import Message, Ready, Retired
from tests.helpers.book import FakeScope, Run, cancel, ready, spawn, told


class TestNames:
    def test_a_second_run_of_a_name_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        assert spawn(book, scope, 1).let_go
        refused = spawn(book, scope, 2)
        assert isinstance(refused.refusal, DuplicateServiceError)
        assert refused.go.is_settled() and not refused.let_go  # its gate stops it
        scope.tasks[1].cancel.assert_not_called()

    def test_a_name_is_free_once_its_task_ended(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        del scope.tasks[1]  # ended; its TaskDone not yet taken
        assert spawn(book, scope, 2).let_go
        book.ended(TaskDone(1, "svc", None, None))  # late: the name stays 2's
        assert isinstance(spawn(book, scope, 3).refusal, DuplicateServiceError)

    def test_a_refused_run_ending_frees_not_the_name(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        spawn(book, scope, 2)
        book.ended(scope.end(2))
        assert isinstance(spawn(book, scope, 3).refusal, DuplicateServiceError)

    def test_a_lost_task_s_second_end_is_ignored(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        del scope.tasks[1]
        book.ended(TaskDone(1, "svc", None, None, overdue=1.0))
        scope.spawned(1)  # as if alive: the name is still held
        assert isinstance(spawn(book, scope, 2).refusal, DuplicateServiceError)

    def test_a_spawn_told_once_its_task_ended_is_dropped(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Cancelled while pending: its end may come before its spawn is told
        run = Run()
        book.spawned(told(1, "svc", (), run))  # not in the scope
        assert not run.go.is_settled()
        assert spawn(book, scope, 2).let_go  # the name was never held


class TestEndLogged:
    CRASH = RuntimeError("crash")
    ENDED = {"service": "svc", "task_id": 1}

    @pytest.mark.parametrize(
        ("error", "overdue", "level", "message"),
        [
            (CRASH, None, "warning", "service failed"),
            (TaskLostError(1), None, "debug", "service lost"),
            (TaskLostError(2), None, "warning", "service failed"),  # another task's
            (CRASH, 1.0, "debug", "lost service ended"),
        ],
    )
    def test_an_end_with_an_error_is_logged_once_with_it(
        self,
        book: Book,
        scope: FakeScope,
        lg: MagicMock,
        error: Exception,
        overdue: float | None,
        level: str,
        message: str,
    ) -> None:
        spawn(book, scope, 1)
        book.ended(TaskDone(1, "svc", None, error, overdue))
        extra = {**self.ENDED, "exception": error}
        assert lg.mock_calls == [getattr(call, level)(message, extra=extra)]

    @pytest.mark.parametrize(
        ("error", "message"),
        [(StoppedError(), "service stopped"), (None, "service ended")],
    )
    def test_any_other_end_is_logged_once(
        self,
        book: Book,
        scope: FakeScope,
        lg: MagicMock,
        error: Exception | None,
        message: str,
    ) -> None:
        spawn(book, scope, 1)
        book.ended(TaskDone(1, "svc", None, error))
        assert lg.mock_calls == [call.debug(message, extra=self.ENDED)]

    def test_another_task_s_stop_its_run_raised_is_a_failure(
        self, book: Book, scope: FakeScope, lg: MagicMock
    ) -> None:
        spawn(book, scope, 1)
        scope.tasks[1].state = TaskState.FAILED
        error = StoppedError("another's")
        book.ended(TaskDone(1, "svc", None, error))
        extra = {**self.ENDED, "exception": error}
        assert lg.mock_calls == [call.warning("service failed", extra=extra)]

    def test_a_retired_run_s_own_stop_is_not_a_failure(
        self, book: Book, scope: FakeScope, lg: MagicMock
    ) -> None:
        """Though its task reads as failed: its stop was set in its process."""
        spawn(book, scope, 1)
        book.retired(Retired("svc", 1))
        scope.tasks[1].state = TaskState.FAILED
        book.ended(TaskDone(1, "svc", None, StoppedError()))
        assert lg.mock_calls == [call.debug("service stopped", extra=self.ENDED)]

    @pytest.mark.parametrize("why", ["duplicate", "waiting", "dependency ended"])
    def test_one_ended_before_it_started_is_logged_as_such(
        self, book: Book, scope: FakeScope, lg: MagicMock, why: str
    ) -> None:
        """Not as a stop, which would read as that of the one running."""
        spawn(book, scope, 1, name="svc" if why == "duplicate" else "db")
        spawn(book, scope, 2, depends_on=() if why == "duplicate" else ("db",))
        if why == "dependency ended":
            book.ended(scope.end(1))
        book.ended(TaskDone(2, "svc", None, StoppedError()))
        extra = {"service": "svc", "task_id": 2}
        assert lg.mock_calls[-1] == call.debug("service never started", extra=extra)

    def test_a_failure_is_logged_though_its_name_has_a_successor(
        self, book: Book, scope: FakeScope, lg: MagicMock
    ) -> None:
        spawn(book, scope, 1)
        del scope.tasks[1]  # ended; its TaskDone not yet taken
        spawn(book, scope, 2)
        book.ended(TaskDone(1, "svc", None, self.CRASH))
        lg.warning.assert_called_once()


class TestStart:
    def test_one_not_ready_however_long_is_never_stopped(
        self, book: Book, scope: FakeScope
    ) -> None:
        """A start takes as long as it takes: an hour, a day."""
        run = spawn(book, scope, 1)
        assert book.expire(86_400.0) is None
        assert not run.ready.is_settled()
        scope.tasks[1].cancel.assert_not_called()

    def test_a_run_ready_is_held_by_the_book_no_more(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Its readiness is the handle's: the book keeps only that it is ready
        run = spawn(book, scope, 1)
        ready(book, 1, run)
        holders = gc.get_referrers(run.ready)
        assert not [h for h in holders if isinstance(h, _Run | tuple)]

    def test_a_readiness_lost_on_its_way_is_not_ready(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Failed by the relay as a worker's settle could not reach it; its
        # Ready comes on the inbox all the same
        db = spawn(book, scope, 1, name="db")
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        db.ready.fail(RuntimeError("lost"))
        book.ready(Ready(1))
        assert not api.let_go


class TestLoop:
    def test_a_successor_buffered_before_an_end_keeps_those_waiting(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Taken after the end, the successor would come too late: the end
        # would fail api, its name held by none
        inbox: Chan[Message] = Chan(None)
        spawn(book, scope, 1, name="db")
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        done = scope.end(1)
        scope.spawned(3)
        successor = Run()
        inbox.send(told(3, "db", (), successor))
        _take(book, done, inbox)  # the end, chosen first by select
        assert api.refusal is None
        ready(book, 3, successor)
        assert api.let_go

    def test_a_ready_buffered_before_an_end_releases_first(
        self, book: Book, scope: FakeScope
    ) -> None:
        inbox: Chan[Message] = Chan(None)
        db = spawn(book, scope, 1, name="db")
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        db.ready.settle(None)
        inbox.send(Ready(1))
        scope.spawned(3)
        _take(book, scope.end(3), inbox)  # another task's end
        assert api.let_go


class TestDependsOn:
    def test_one_whose_dependencies_are_ready_starts_at_once(
        self, book: Book, scope: FakeScope
    ) -> None:
        ready(book, 1, spawn(book, scope, 1, name="db"))
        assert spawn(book, scope, 2, name="api", depends_on=("db",)).let_go

    def test_one_waits_for_a_dependency_spawned_after_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        db = spawn(book, scope, 2, name="db")
        assert not api.go.is_settled()
        ready(book, 2, db)
        assert api.let_go

    def test_one_waits_for_each_of_its_dependencies(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db", "cache"))
        ready(book, 2, spawn(book, scope, 2, name="db"))
        assert not api.go.is_settled()
        ready(book, 3, spawn(book, scope, 3, name="cache"))
        assert api.let_go

    def test_the_manager_settles_a_readiness_told_before_it_arrived(
        self, book: Book, scope: FakeScope
    ) -> None:
        # The Ready comes on the inbox, the settle on the readiness's own Chan
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        db = spawn(book, scope, 2, name="db")
        book.ready(Ready(2))
        assert db.ready.wait(0) is None
        assert api.let_go

    def test_a_ready_taken_after_the_task_ended_fails_those_waiting(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Its end is known here before the manager takes its Ready: let go,
        # those waiting would find it gone
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        db = spawn(book, scope, 2, name="db")
        done = scope.end(2)
        ready(book, 2, db)
        assert not api.go.is_settled()
        book.ended(done)
        assert isinstance(api.refusal, DependencyError)

    def test_a_waiter_on_two_is_not_let_go_by_one_while_the_other_ended(
        self, book: Book, scope: FakeScope
    ) -> None:
        ready(book, 1, spawn(book, scope, 1, name="cache"))
        done = scope.end(1)  # its TaskDone not taken yet
        api = spawn(book, scope, 2, name="api", depends_on=("db", "cache"))
        ready(book, 3, spawn(book, scope, 3, name="db"))
        assert not api.go.is_settled()
        book.ended(done)
        assert isinstance(api.refusal, DependencyError)
        assert api.refusal.dependency == "cache"

    def test_a_spawn_after_its_dependency_ended_waits_and_fails(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Its caller may have seen the end: its TaskDone is yet to be taken
        ready(book, 1, spawn(book, scope, 1, name="db"))
        done = scope.end(1)
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        assert not api.go.is_settled()
        book.ended(done)
        assert isinstance(api.refusal, DependencyError)

    def test_a_dependency_that_ended_is_not_ready(
        self, book: Book, scope: FakeScope
    ) -> None:
        ready(book, 1, spawn(book, scope, 1, name="db"))
        book.ended(scope.end(1))
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        assert not api.go.is_settled()
        ready(book, 3, spawn(book, scope, 3, name="db"))  # its successor
        assert api.let_go

    def test_a_dependency_ending_fails_those_waiting_on_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        spawn(book, scope, 2, name="db")
        cause = RuntimeError("setup")
        scope.end(2)
        book.ended(TaskDone(2, "db", None, cause))
        assert isinstance(api.refusal, DependencyError)
        assert api.refusal.dependency == "db"
        assert api.refusal.__cause__ is cause
        assert api.go.is_settled() and not api.let_go

    def test_the_failure_goes_up_each_level(self, book: Book, scope: FakeScope) -> None:
        web = spawn(book, scope, 1, name="web", depends_on=("api",))
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        spawn(book, scope, 3, name="db")
        book.ended(scope.end(3))
        assert isinstance(api.refusal, DependencyError)
        assert web.refusal is None  # api's end is yet to come
        book.ended(scope.end(2))  # its gate stopped it
        assert isinstance(web.refusal, DependencyError)
        assert web.refusal.dependency == "api"

    def test_one_ready_that_ends_fails_those_still_waiting_on_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db", "cache"))
        ready(book, 2, spawn(book, scope, 2, name="db"))
        book.ended(scope.end(2))
        assert isinstance(api.refusal, DependencyError)

    def test_a_dependency_with_a_successor_fails_none(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        spawn(book, scope, 2, name="db")
        done = scope.end(2)  # its end not taken yet
        db = spawn(book, scope, 3, name="db")  # the name is free: a successor
        book.ended(done)
        assert api.refusal is None
        ready(book, 3, db)
        assert api.let_go

    def test_a_held_run_that_ended_is_dropped(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        book.ended(scope.end(1))  # cancelled while it waited
        ready(book, 2, spawn(book, scope, 2, name="db"))
        assert not api.go.is_settled()
        assert book.expire(1000.0) is None


class TestCycle:
    def test_the_spawn_closing_a_cycle_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        a = spawn(book, scope, 1, name="a", depends_on=("b",))
        b = spawn(book, scope, 2, name="b", depends_on=("c",))
        c = spawn(book, scope, 3, name="c", depends_on=("a",))
        assert isinstance(c.refusal, DependencyCycleError)
        assert c.refusal.cycle == ["c", "a", "b", "c"]
        assert c.go.is_settled() and not c.let_go
        # c was never taken: those waiting on it wait on, as for one not spawned
        assert b.refusal is None and not b.go.is_settled()
        assert a.refusal is None and not a.go.is_settled()

    def test_those_waiting_on_a_refused_name_start_after_a_correct_one(
        self, book: Book, scope: FakeScope
    ) -> None:
        a = spawn(book, scope, 1, name="a", depends_on=("b",))
        c = spawn(book, scope, 2, name="c", depends_on=("b",))
        refused = spawn(book, scope, 3, name="b", depends_on=("a",))
        assert isinstance(refused.refusal, DependencyCycleError)
        book.ended(scope.end(3))  # its gate stopped it
        ready(book, 4, spawn(book, scope, 4, name="b"))
        assert a.let_go and c.let_go

    def test_a_service_depending_on_itself_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = spawn(book, scope, 1, name="a", depends_on=("a",))
        assert isinstance(run.refusal, DependencyCycleError)
        assert run.refusal.cycle == ["a", "a"]

    def test_one_that_has_ended_closes_no_cycle(
        self, book: Book, scope: FakeScope
    ) -> None:
        ready(book, 1, spawn(book, scope, 1, name="x"))
        ready(book, 2, spawn(book, scope, 2, name="d", depends_on=("x",)))
        ready(book, 3, spawn(book, scope, 3, name="a", depends_on=("d",)))
        book.ended(scope.end(1))
        scope.end(2)  # ended; its TaskDone not taken yet
        x = spawn(book, scope, 4, name="x", depends_on=("a",))
        assert x.refusal is None and x.let_go
        assert cancel(book, scope).held == {3: [], 4: [3]}

    def test_a_shared_dependency_is_no_cycle(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="db")
        spawn(book, scope, 2, name="a", depends_on=("db",))
        b = spawn(book, scope, 3, name="b", depends_on=("db", "a"))
        assert b.refusal is None and not b.go.is_settled()  # held, not refused


class TestCancel:
    def tiers(self, book: Book, scope: FakeScope) -> None:
        """db (1), api (2) on db, web (3) on api and db: all ready."""
        ready(book, 1, spawn(book, scope, 1, name="db"))
        ready(book, 2, spawn(book, scope, 2, name="api", depends_on=("db",)))
        ready(book, 3, spawn(book, scope, 3, name="web", depends_on=("api", "db")))

    def test_each_is_held_below_those_it_depends_on(
        self, book: Book, scope: FakeScope
    ) -> None:
        self.tiers(book, scope)
        came = cancel(book, scope)
        assert came.held == {1: [], 2: [1], 3: [2, 1]}
        assert came.told == [3]  # the one none depends on

    def test_one_in_no_dependency_is_not_held(
        self, book: Book, scope: FakeScope
    ) -> None:
        """Told with all others not held; one waiting for a name not spawned too."""
        self.tiers(book, scope)
        spawn(book, scope, 4, name="alone")
        spawn(book, scope, 5, name="waits", depends_on=("absent",))
        assert sorted(cancel(book, scope).held) == [1, 2, 3]

    def test_one_that_has_ended_orders_none(self, book: Book, scope: FakeScope) -> None:
        self.tiers(book, scope)
        book.ended(scope.end(2))
        assert cancel(book, scope).held == {1: [], 3: [1]}
        scope.end(1)  # its TaskDone not taken yet
        assert cancel(book, scope).held == {}

    def test_a_run_spawned_once_a_cancel_came_is_not_taken(
        self, book: Book, scope: FakeScope
    ) -> None:
        cancel(book, scope)
        assert not spawn(book, scope, 1).go.is_settled()
        assert not book.running()

    def test_a_run_is_not_taken_if_a_cancel_comes_meanwhile(
        self, book: Book, scope: FakeScope, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Between the manager's look at the task and the run it takes."""

        def looked_up(task_id: int) -> MagicMock | None:
            cancel(book, SimpleNamespace(task=scope.tasks.get))
            return scope.tasks.get(task_id)

        monkeypatch.setattr(scope, "task", looked_up)
        assert not spawn(book, scope, 1).go.is_settled()
        assert not book.running()

    def test_one_waiting_starts_no_more_once_a_cancel_came(
        self, book: Book, scope: FakeScope
    ) -> None:
        db = spawn(book, scope, 1, name="db")
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        cancel(book, scope)
        ready(book, 1, db)
        assert not api.go.is_settled()  # its stop ends it


def test_the_package_exports_its_api() -> None:
    """A name added here is added to the API on purpose."""
    assert sorted(appinfra.service.__all__) == [
        "AsyncService",
        "Config",
        "DependencyCycleError",
        "DependencyError",
        "DuplicateServiceError",
        "Error",
        "NotReadyError",
        "RestartPolicy",
        "ScheduledService",
        "Service",
        "ServiceTask",
        "Services",
        "SetupError",
    ]
