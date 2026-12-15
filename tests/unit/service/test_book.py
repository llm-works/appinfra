# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps: names, dependencies and start deadlines,
on a fake clock; its ordered stop; and the package's public API."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import appinfra.service
from appinfra.runtime import Chan, Promise, StopSignal, TaskDone
from appinfra.service import (
    Config,
    DependencyCycleError,
    DependencyError,
    DuplicateServiceError,
)
from appinfra.service.manager import (
    Book,
    Message,
    Readiness,
    Ready,
    Spawned,
    Started,
    TimedOut,
    _stop_in_order,
    _take,
    manage,
)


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


class Ends:
    """The manager's ends on a fake clock: an end comes at the time it is
    scheduled for, and a receive with none due by its timeout lets the
    clock run to it and raises TimeoutError."""

    def __init__(self, scope: FakeScope) -> None:
        self.now = 0.0
        self._scope = scope
        self._due: list[tuple[float, int]] = []  # (time, task id), in time order
        self.cancelled: list[tuple[float, int]] = []  # (time, task id)
        self.killed: list[tuple[float, int]] = []

    def clock(self) -> float:
        return self.now

    def recv(self, timeout: float) -> TaskDone:
        if self._due and self._due[0][0] <= self.now + timeout:
            at, task_id = self._due.pop(0)
            self.now = max(self.now, at)
            return self._scope.end(task_id)
        self.now += timeout
        raise TimeoutError

    def stops_after(self, task_id: int, seconds: float | None) -> None:
        """Have *task_id*'s cancel end it *seconds* later; None: never."""

        def cancel() -> None:
            self.cancelled.append((self.now, task_id))
            if seconds is not None:
                self._due.append((self.now + seconds, task_id))
                self._due.sort()

        task = self._scope.tasks[task_id]
        task.cancel.side_effect = cancel
        task.kill.side_effect = lambda: self.killed.append((self.now, task_id))

    def stop(self, book: Book, timeout: float) -> None:
        """Run the ordered stop from now, within *timeout*."""
        _stop_in_order(
            book,
            self._scope,  # type: ignore[arg-type]
            self.now + timeout,
            self.recv,
            self.clock,
        )


class Run:
    """A service's task as the manager is told of it: its go and readiness."""

    def __init__(self) -> None:
        self.go: Promise[None] = Promise()
        self.ready: Readiness = Promise()

    @property
    def let_go(self) -> bool:
        """True once the manager let the task start."""
        if not self.go.is_settled():
            return False
        try:
            self.go.wait(0)
        except Exception:
            return False
        return True

    @property
    def refusal(self) -> BaseException | None:
        """Why the manager refused the task, if it did."""
        try:
            self.ready.wait(0)
        except TimeoutError:  # not settled
            return None
        except Exception as e:
            return e
        return None


@pytest.fixture
def scope() -> FakeScope:
    return FakeScope()


@pytest.fixture
def book(scope: FakeScope) -> Book:
    return Book(MagicMock(), scope, start_timeout=10.0)  # type: ignore[arg-type]


def spawn(
    book: Book,
    scope: FakeScope,
    task_id: int,
    now: float = 0.0,
    name: str = "svc",
    depends_on: tuple[str, ...] = (),
) -> Run:
    """Spawn the task *task_id* in *scope* under *name*, and tell *book*;
    once let go, its run starts at *now*."""
    scope.spawned(task_id)
    run = Run()
    book.spawned(Spawned(task_id, name, depends_on, run.go, run.ready), now)
    if run.let_go:
        book.started(Started(task_id), now)
    return run


def ready(book: Book, task_id: int, run: Run) -> None:
    """*run* of *task_id* announces itself ready, as its task does."""
    run.ready.settle(None)
    book.ready(Ready(task_id))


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
        book.spawned(Spawned(1, "svc", (), run.go, run.ready), 0.0)  # not in the scope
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
        book.spawned(Spawned(1, "svc", (), run.go, run.ready), 0.0)
        assert run.let_go
        assert book.expire(1000.0) is None
        book.started(Started(1), 1000.0)
        assert book.expire(1000.0) == 1010.0


class TestLoop:
    def test_a_spawn_buffered_before_its_task_s_end_is_taken_first(
        self, book: Book, scope: FakeScope
    ) -> None:
        inbox: Chan[Message] = Chan(None)
        scope.spawned(1)
        inbox.send(Spawned(1, "svc", (), Promise(), Promise()))
        _take(book, scope.end(1), inbox, 0.0)  # the end, chosen first by select
        assert spawn(book, scope, 2).let_go  # the name is free

    def test_a_ready_buffered_before_an_end_releases_first(
        self, book: Book, scope: FakeScope
    ) -> None:
        inbox: Chan[Message] = Chan(None)
        db = spawn(book, scope, 1, name="db")
        api = spawn(book, scope, 2, name="api", depends_on=("db",))
        db.ready.settle(None)
        inbox.send(Ready(1))
        scope.spawned(3)
        _take(book, scope.end(3), inbox, 0.0)  # another task's end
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

    def test_one_held_past_the_start_timeout_is_logged_once(
        self, scope: FakeScope
    ) -> None:
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0)  # type: ignore[arg-type]
        api = spawn(book, scope, 1, now=100.0, name="api", depends_on=("db", "cache"))
        ready(book, 2, spawn(book, scope, 2, now=100.0, name="cache"))
        assert book.expire(105.0) == 110.0
        lg.warning.assert_not_called()
        assert book.expire(110.0) is None
        lg.warning.assert_called_once_with(
            "service waiting on its dependencies",
            extra={"service": "api", "waiting_on": ["db"]},
        )
        book.expire(1000.0)
        lg.warning.assert_called_once()
        assert not api.go.is_settled()  # it waits on

    def test_one_let_go_in_time_is_not_logged(self, scope: FakeScope) -> None:
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0)  # type: ignore[arg-type]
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
        assert isinstance(b.refusal, DependencyError)  # it waited on c
        assert b.refusal.__cause__ is c.refusal
        assert a.refusal is None  # b's end is yet to come
        book.ended(scope.end(2))
        assert isinstance(a.refusal, DependencyError)

    def test_a_service_depending_on_itself_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        run = spawn(book, scope, 1, name="a", depends_on=("a",))
        assert isinstance(run.refusal, DependencyCycleError)
        assert run.refusal.cycle == ["a", "a"]

    def test_a_cycle_through_a_run_whose_end_is_not_taken_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        # The stop orders by every run the book holds, ended or not
        ready(book, 1, spawn(book, scope, 1, name="x"))
        ready(book, 2, spawn(book, scope, 2, name="d", depends_on=("x",)))
        ready(book, 3, spawn(book, scope, 3, name="a", depends_on=("d",)))
        book.ended(scope.end(1))
        scope.end(2)  # ended; its TaskDone not taken yet
        x = spawn(book, scope, 4, name="x", depends_on=("a",))
        assert isinstance(x.refusal, DependencyCycleError)
        assert x.refusal.cycle == ["x", "a", "d", "x"]
        book.stop_order()  # no CycleError

    def test_a_shared_dependency_is_no_cycle(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="db")
        spawn(book, scope, 2, name="a", depends_on=("db",))
        b = spawn(book, scope, 3, name="b", depends_on=("db", "a"))
        assert b.refusal is None and not b.go.is_settled()  # held, not refused


def chain(book: Book, scope: FakeScope) -> None:
    """db (1) <- api (2) <- web (3): web depends on api, api on db."""
    spawn(book, scope, 1, name="db")
    spawn(book, scope, 2, name="api", depends_on=("db",))
    spawn(book, scope, 3, name="web", depends_on=("api",))


class TestHeights:
    def test_a_run_is_as_high_as_its_longest_path_down(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="db")
        spawn(book, scope, 2, name="api", depends_on=("db",))
        spawn(book, scope, 3, name="web", depends_on=("api", "db"))  # a diamond
        spawn(book, scope, 4, name="alone")
        assert book.heights() == {1: 0, 2: 1, 3: 2, 4: 0}

    def test_a_dependency_not_spawned_adds_no_level(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="api", depends_on=("db",))
        assert book.heights() == {1: 0}


class TestStopOrder:
    def test_each_stops_once_those_depending_on_it_have_ended(
        self, book: Book, scope: FakeScope
    ) -> None:
        chain(book, scope)
        ends = Ends(scope)
        for task_id in (1, 2, 3):
            ends.stops_after(task_id, 1.0)
        ends.stop(book, 30.0)
        assert ends.cancelled == [(0.0, 3), (1.0, 2), (2.0, 1)]
        assert ends.killed == []

    def test_one_ended_already_frees_what_it_used(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="db")
        spawn(book, scope, 2, name="api", depends_on=("db",))
        ends = Ends(scope)
        ends.stops_after(1, 1.0)
        scope.end(2)  # ended before the stop; its end not taken
        ends.stop(book, 30.0)
        assert ends.cancelled == [(0.0, 1)]

    def test_each_gets_an_equal_share_of_the_time_left(
        self, book: Book, scope: FakeScope
    ) -> None:
        # None stops: each is killed at its share, and the last at the end
        chain(book, scope)
        ends = Ends(scope)
        for task_id in (1, 2, 3):
            ends.stops_after(task_id, None)
        ends.stop(book, 30.0)
        assert ends.killed == [(10.0, 3), (20.0, 2), (30.0, 1)]

    def test_a_hung_dependent_leaves_its_dependencies_their_stop(
        self, book: Book, scope: FakeScope
    ) -> None:
        chain(book, scope)
        ends = Ends(scope)
        ends.stops_after(3, None)
        ends.stops_after(2, 1.0)
        ends.stops_after(1, 1.0)
        ends.stop(book, 30.0)
        assert ends.killed == [(10.0, 3)]
        assert ends.cancelled == [(0.0, 3), (10.0, 2), (11.0, 1)]

    def test_time_a_level_leaves_goes_to_those_below(
        self, book: Book, scope: FakeScope
    ) -> None:
        chain(book, scope)
        ends = Ends(scope)
        ends.stops_after(3, 0.1)
        ends.stops_after(2, None)  # its share: half of the 2.9s left
        ends.stops_after(1, None)
        ends.stop(book, 3.0)
        assert ends.killed == [(pytest.approx(1.55), 2), (pytest.approx(3.0), 1)]

    def test_runs_with_no_dependencies_get_the_whole_timeout(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, name="a")
        spawn(book, scope, 2, name="b")
        ends = Ends(scope)
        ends.stops_after(1, None)
        ends.stops_after(2, 5.0)
        ends.stop(book, 30.0)
        assert ends.cancelled == [(0.0, 1), (0.0, 2)]
        assert ends.killed == [(30.0, 1)]


def test_the_scope_closes_whatever_the_ordered_stop_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: Book) -> None:
        raise RuntimeError("stop order")

    monkeypatch.setattr(Book, "stop_order", broken)
    scope = MagicMock()
    stop = StopSignal()
    stop.set()  # the Services is stopping: the serve loop returns at once
    with pytest.raises(RuntimeError, match="stop order"):
        manage(MagicMock(), Chan(None), Chan(None), scope, Config(), stop)
    scope.close.assert_called_once()
    scope.__exit__.assert_called_once()  # its close kills what is left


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
        "ScheduledService",
        "Service",
        "ServiceTask",
        "Services",
        "SetupError",
        "StartTimeoutError",
    ]
