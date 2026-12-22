# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps: names, dependencies and start deadlines,
on a fake clock; and the package's public API."""

from __future__ import annotations

import gc
from typing import Any
from unittest.mock import MagicMock

import appinfra.service
from appinfra.runtime import Chan, ChanReply, StopSignal, TaskDone
from appinfra.service import (
    DependencyCycleError,
    DependencyError,
    DuplicateServiceError,
)
from appinfra.service.book import Book, _Run
from appinfra.service.manager import _take
from appinfra.service.messages import (
    Finalizing,
    Message,
    Ready,
    Remove,
    Started,
    TimedOut,
)
from tests.helpers.book import FakeScope, Run, ready, spawn, told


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
        book.spawned(told(1, "svc", (), run), 0.0)  # not in the scope
        assert not run.go.is_settled()
        assert spawn(book, scope, 2).let_go  # the name was never held


class TestDeadline:
    def test_one_not_ready_by_its_deadline_is_stopped(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = spawn(book, scope, 1, now=100.0)
        assert book.expire(109.9) == 110.0
        scope.tasks[1].cancel.assert_not_called()
        assert book.expire(110.0) is None
        assert run.ready.wait(0) == TimedOut(10.0)  # the start timeout it missed
        scope.tasks[1].cancel.assert_called_once()

    def test_one_ready_in_time_runs_on(self, book: Book, scope: FakeScope) -> None:
        run = spawn(book, scope, 1, now=100.0)
        run.ready.settle(None)
        assert book.expire(110.0) is None
        assert run.ready.wait(0) is None
        scope.tasks[1].cancel.assert_not_called()

    def test_a_run_ready_is_held_by_the_book_no_more(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Its readiness is the handle's: the book, its deadline included,
        # keeps only that it is ready
        run = spawn(book, scope, 1, now=100.0)
        ready(book, 1, run)
        holders = gc.get_referrers(run.ready)
        assert not [h for h in holders if isinstance(h, _Run | tuple)]
        assert book.expire(110.0) is None
        scope.tasks[1].cancel.assert_not_called()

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

    def test_a_readiness_lost_on_its_way_is_stopped_at_its_deadline(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Never confirmed ready: those depending on it would wait for good
        run = spawn(book, scope, 1, now=100.0)
        run.ready.fail(RuntimeError("lost"))
        book.ready(Ready(1))
        assert book.expire(109.9) == 110.0
        scope.tasks[1].cancel.assert_not_called()
        assert book.expire(110.0) is None
        scope.tasks[1].cancel.assert_called_once()

    def test_a_readiness_lost_as_the_deadline_passes_is_stopped(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Failed by the relay between the manager's look and its own settle
        run = spawn(book, scope, 1, now=100.0)
        lost = RuntimeError("lost")
        run.ready.fail(lost)
        book._expire(1, run.ready)
        scope.tasks[1].cancel.assert_called_once()
        book._lg.warning.assert_called_once_with(  # type: ignore[attr-defined]
            "service readiness lost", extra={"service": "svc", "exception": lost}
        )

    def test_a_ready_as_the_deadline_passes_wins(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Settled by its worker between the manager's look and its own settle
        run = spawn(book, scope, 1, now=100.0)
        run.ready.settle(None)
        book._expire(1, run.ready)
        assert run.ready.wait(0) is None
        scope.tasks[1].cancel.assert_not_called()

    def test_a_ready_after_the_deadline_is_ignored(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = spawn(book, scope, 1, now=100.0)
        book.expire(110.0)
        run.ready.settle(None)  # announced as its stop came
        assert run.ready.wait(0) == TimedOut(10.0)

    def test_an_ended_run_is_not_stopped(self, book: Book, scope: FakeScope) -> None:
        run = spawn(book, scope, 1, now=100.0)
        book.ended(scope.end(1))
        assert book.expire(110.0) is None
        assert not run.ready.is_settled()

    def test_a_run_ended_before_its_end_is_taken_is_not_timed_out(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = spawn(book, scope, 1, now=100.0)
        scope.end(1)  # ended in time; its TaskDone not taken yet
        assert book.expire(110.0) is None
        assert not run.ready.is_settled()  # its end tells why it was not ready
        book._lg.warning.assert_not_called()  # type: ignore[attr-defined]

    def test_deadlines_come_in_order(self, book: Book, scope: FakeScope) -> None:
        spawn(book, scope, 1, now=100.0)
        book.ended(scope.end(1))
        spawn(book, scope, 2, now=105.0, name="other")
        assert book.expire(100.0) == 115.0  # the ended run's is dropped

    def test_no_deadline_runs_before_the_run_starts(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Let go, its task may wait for a worker: the deadline is not running
        scope.spawned(1)
        run = Run()
        book.spawned(told(1, "svc", (), run), 0.0)
        assert run.let_go
        assert book.expire(1000.0) is None
        book.started(Started(1), 1000.0)
        assert book.expire(1000.0) == 1010.0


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
        _take(book, done, inbox, 0.0, StopSignal())  # the end, chosen first by select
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
        _take(book, scope.end(3), inbox, 0.0, StopSignal())  # another task's end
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

    def test_one_waiting_has_no_deadline(self, book: Book, scope: FakeScope) -> None:
        api = spawn(book, scope, 1, now=100.0, name="api", depends_on=("db",))
        assert book.expire(500.0) is None
        assert not api.ready.is_settled()

    def test_a_dependency_past_its_deadline_releases_nothing(
        self, book: Book, scope: FakeScope
    ) -> None:
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        db = spawn(book, scope, 2, now=100.0, name="db")
        book.expire(110.0)  # db timed out, and is stopped
        ready(book, 2, db)  # announced as its stop came
        assert db.ready.wait(0) == TimedOut(10.0)
        assert not api.go.is_settled()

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

    def test_one_waiting_on_a_service_not_spawned_is_logged_once(
        self, scope: FakeScope
    ) -> None:
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
        api = spawn(book, scope, 1, now=100.0, name="api", depends_on=("db", "cache"))
        ready(book, 2, spawn(book, scope, 2, now=100.0, name="cache"))
        assert book.expire(105.0) == 110.0
        lg.warning.assert_not_called()
        assert book.expire(110.0) is None
        lg.warning.assert_called_once_with(
            "service waiting on services not started",
            extra={"service": "api", "waiting_on": ["db"]},
        )
        book.expire(1000.0)
        lg.warning.assert_called_once()
        assert not api.go.is_settled()  # it waits on

    def test_one_waiting_on_a_service_still_starting_is_not_logged(
        self, scope: FakeScope
    ) -> None:
        # Its dependency has its own deadline, and its end fails those waiting
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
        api = spawn(book, scope, 1, name="api", depends_on=("db",))
        spawn(book, scope, 2, now=5.0, name="db")  # started; not ready yet
        book.expire(10.0)
        lg.warning.assert_not_called()
        assert not api.go.is_settled()

    def test_one_waiting_on_a_service_queued_for_a_worker_is_logged(
        self, scope: FakeScope
    ) -> None:
        # Let go, its task waits for a worker: no deadline runs for it yet
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
        spawn(book, scope, 1, name="api", depends_on=("db",))
        scope.spawned(2)
        db = Run()
        book.spawned(told(2, "db", (), db), 0.0)
        assert db.let_go
        book.expire(10.0)
        lg.warning.assert_called_once_with(
            "service waiting on services not started",
            extra={"service": "api", "waiting_on": ["db"]},
        )

    def test_one_waiting_on_a_service_held_itself_is_not_logged(
        self, scope: FakeScope
    ) -> None:
        # The one held is logged for what it waits on, if anything
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
        spawn(book, scope, 1, name="web", depends_on=("api",))
        spawn(book, scope, 2, name="api", depends_on=("db",))
        spawn(book, scope, 3, now=5.0, name="db")  # started; not ready yet
        book.expire(10.0)
        lg.warning.assert_not_called()

    def test_one_let_go_in_time_is_not_logged(self, scope: FakeScope) -> None:
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
        spawn(book, scope, 1, name="api", depends_on=("db",))
        ready(book, 2, spawn(book, scope, 2, name="db"))
        book.expire(1000.0)
        lg.warning.assert_not_called()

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

    def test_a_cycle_through_a_run_whose_end_is_not_taken_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        ready(book, 1, spawn(book, scope, 1, name="x"))
        ready(book, 2, spawn(book, scope, 2, name="d", depends_on=("x",)))
        ready(book, 3, spawn(book, scope, 3, name="a", depends_on=("d",)))
        book.ended(scope.end(1))
        scope.end(2)  # ended; its TaskDone not taken yet
        x = spawn(book, scope, 4, name="x", depends_on=("a",))
        assert isinstance(x.refusal, DependencyCycleError)
        assert x.refusal.cycle == ["x", "a", "d", "x"]

    def test_a_shared_dependency_is_no_cycle(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="db")
        spawn(book, scope, 2, name="a", depends_on=("db",))
        b = spawn(book, scope, 3, name="b", depends_on=("db", "a"))
        assert b.refusal is None and not b.go.is_settled()  # held, not refused


def ending(book: Book, task_id: int) -> ChanReply[None]:
    """The run of *task_id* left its run() on its stop: the reply it waits on."""
    reply: ChanReply[None] = ChanReply()
    book.finalizing(Finalizing(task_id, reply))
    return reply


def answered(reply: ChanReply[None]) -> bool:
    try:
        reply.wait(0)
    except TimeoutError:
        return False
    return True


class StopsAsDrained:
    """An inbox holding one message, whose stop is set as it is drained: as
    a cancel landing after the manager checked its stop."""

    def __init__(self, stop: StopSignal, msg: Message) -> None:
        self._stop, self._left = stop, [msg]

    def recv(self, timeout: float) -> Message:
        if not self._left:
            raise TimeoutError
        self._stop.set()
        return self._left.pop()


class TestEnding:
    def tiers(self, book: Book, scope: FakeScope) -> None:
        """db (1), api (2) on db, web (3) on api and db: all ready."""
        ready(book, 1, spawn(book, scope, 1, name="db"))
        ready(book, 2, spawn(book, scope, 2, name="api", depends_on=("db",)))
        ready(book, 3, spawn(book, scope, 3, name="web", depends_on=("api", "db")))

    def test_while_the_services_run_one_stopped_finalizes_at_once(
        self, book: Book, scope: FakeScope
    ) -> None:
        self.tiers(book, scope)
        assert answered(ending(book, 1))  # cancelled alone: those on it run on

    def test_at_a_stop_each_finalizes_after_those_depending_on_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        self.tiers(book, scope)
        book.stop_restarts()
        db, api, web = ending(book, 1), ending(book, 2), ending(book, 3)
        assert answered(web) and not answered(api) and not answered(db)
        book.ended(scope.end(3))
        assert answered(api) and not answered(db)
        book.ended(scope.end(2))
        assert answered(db)
        book.ended(scope.end(1))
        assert not book.running()

    def test_one_asking_once_those_on_it_have_ended_finalizes_at_once(
        self, book: Book, scope: FakeScope
    ) -> None:
        self.tiers(book, scope)
        book.stop_restarts()
        book.ended(scope.end(3))
        book.ended(scope.end(2))
        assert answered(ending(book, 1))

    def test_one_held_at_the_stop_is_waited_for_until_its_end(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="db")  # never ready: api is held
        spawn(book, scope, 2, name="api", depends_on=("db",))
        book.stop_restarts()
        db = ending(book, 1)
        assert not answered(db)
        book.ended(scope.end(2))  # its gate stopped it
        assert answered(db)

    def test_one_ending_before_those_on_it_still_finalizes(
        self, book: Book, scope: FakeScope
    ) -> None:
        """Lost with them, its end taken first: it does not wait for good."""
        self.tiers(book, scope)
        book.stop_restarts()
        db, api = ending(book, 1), ending(book, 2)
        book.ended(scope.end(1))
        assert answered(db)
        book.ended(scope.end(2))
        assert answered(api)

    def test_one_removed_before_the_stop_waits_for_none_on_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        """Cut loose from them by its removal: its own cancel's time is its own."""
        self.tiers(book, scope)
        removed: ChanReply[Any] = ChanReply()
        book.remove(Remove("db", 2.0, removed))
        book.stop_restarts()
        assert answered(ending(book, 1))
        assert not answered(ending(book, 2))  # api: web runs on

    def test_one_removed_while_held_finalizes_at_once(
        self, book: Book, scope: FakeScope
    ) -> None:
        self.tiers(book, scope)
        book.stop_restarts()
        db = ending(book, 1)
        assert not answered(db)
        book.remove(Remove("db", 2.0, ChanReply()))
        assert answered(db)

    def test_one_asking_as_the_stop_lands_mid_drain_is_held(
        self, book: Book, scope: FakeScope
    ) -> None:
        """The stop set after the manager last looked: looked at again per message."""
        self.tiers(book, scope)
        stop = StopSignal()
        db: ChanReply[None] = ChanReply()
        inbox = StopsAsDrained(stop, Finalizing(1, db))
        scope.spawned(4)
        _take(book, scope.end(4), inbox, 0.0, stop)  # type: ignore[arg-type]
        assert not answered(db)

    def test_a_manager_closing_lets_those_waiting_finalize(
        self, book: Book, scope: FakeScope
    ) -> None:
        self.tiers(book, scope)
        book.stop_restarts()
        db = ending(book, 1)
        book.closed()
        assert answered(db)

    def test_a_run_spawned_as_the_services_stop_is_not_taken(
        self, book: Book, scope: FakeScope
    ) -> None:
        book.stop_restarts()
        spawn(book, scope, 1)
        assert not book.running()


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
        "StartTimeoutError",
    ]
