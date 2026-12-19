# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""RestartPolicy, and the restarts a Services' manager makes, on a fake clock."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Chan,
    ChanReply,
    StoppedError,
    StopSignal,
    TaskDone,
    TaskLostError,
)
from appinfra.service import (
    Config,
    DependencyError,
    DuplicateServiceError,
    RestartPolicy,
    Service,
    Services,
)
from appinfra.service.book import Book
from appinfra.service.manager import _serve, manage
from appinfra.service.messages import Current, Forget, Message, Remove
from tests.helpers.book import FakeScope, ready, respawn, spawn, stub

ONCE = RestartPolicy(delay=1.0, max_restarts=1)
NOW = RestartPolicy(delay=0.0)


def fail(scope: FakeScope, task_id: int, error: BaseException | None) -> TaskDone:
    """*task_id*'s task has ended with *error*: its end, as the manager gets it."""
    del scope.tasks[task_id]
    return TaskDone(task_id, "svc", None, error)


def lookup(book: Book, after: int | None = None) -> ChanReply[Any]:
    reply: ChanReply[Any] = ChanReply()
    book.current(Current("svc", after, reply))
    return reply


def remove(book: Book, timeout: float = 5.0, now: float = 0.0) -> ChanReply[Any]:
    reply: ChanReply[Any] = ChanReply()
    book.remove(Remove("svc", timeout, reply), now)
    return reply


class TestPolicy:
    def test_the_delay_grows_by_the_backoff_up_to_max_delay(self) -> None:
        policy = RestartPolicy(delay=1.0, backoff=2.0, max_delay=5.0)
        assert [policy.delay_of(n) for n in range(1, 5)] == [1.0, 2.0, 4.0, 5.0]

    def test_a_delay_tiny_against_max_delay_does_not_overflow(self) -> None:
        # max_delay / delay is past the largest float
        assert RestartPolicy(delay=1e-310, max_delay=60.0).delay_of(1) == 1e-310

    def test_a_huge_backoff_reaches_max_delay_without_overflow(self) -> None:
        policy = RestartPolicy(delay=1e-200, backoff=1e200, max_delay=60.0)
        assert policy.delay_of(3) == 60.0  # 1e200 ** 2 is past the largest float

    @pytest.mark.parametrize(
        "fields",
        [
            {"on": "never"},
            {"max_restarts": -1},
            {"delay": -1.0},
            {"backoff": 0.5},
            {"window": 0.0},
            {"delay": 2.0, "max_delay": 1.0},
            {"max_delay": math.inf},
            {"delay": math.nan},
            {"backoff": math.inf},
            {"window": math.nan},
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

    def test_a_restart_past_the_window_counts_no_more(
        self, book: Book, scope: FakeScope
    ) -> None:
        policy = RestartPolicy(delay=0.0, max_restarts=1, window=10.0)
        spawn(book, scope, 1, restart=policy)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        task_id, run = scope.respawned[0]
        ready(book, task_id, run)
        book.ended(fail(scope, task_id, RuntimeError()))
        book.expire(20.0)
        assert len(scope.respawned) == 2  # the one at 0 has left the window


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
        book.stop_restarts()  # nothing restarts from now on
        book.ended(fail(scope, 1, RuntimeError()))
        assert isinstance(api.refusal, DependencyError)

    def test_one_held_through_a_backoff_is_not_logged_as_waiting(
        self, scope: FakeScope
    ) -> None:
        lg = MagicMock()
        book = Book(lg, scope, start_timeout=10.0, respawn=respawn(scope))  # type: ignore[arg-type]
        later = RestartPolicy(delay=60.0, max_delay=60.0)
        spawn(book, scope, 1, name="svc", restart=later)
        spawn(book, scope, 2, name="api", depends_on=("svc",))
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(5.0)
        book.expire(10.0)  # past api's deadline, svc's restart due at 65
        assert all(
            c.args[0] != "service waiting on services not started"
            for c in lg.warning.call_args_list
        )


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

    def test_a_lookup_given_up_on_is_forgotten(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        reply: ChanReply[Any] = ChanReply()
        book.current(Current("svc", 1, reply))
        book.forget(Forget("svc", reply))  # its caller timed out
        book.ended(fail(scope, 1, RuntimeError()))
        with pytest.raises(TimeoutError):
            reply.wait(0)  # dropped, not answered

    def test_a_lookup_given_up_on_tells_the_manager(self) -> None:
        inbox: Chan[Message] = Chan(None)
        services = cast(Services, SimpleNamespace(_inbox=inbox, _thread=[]))
        with pytest.raises(TimeoutError):
            Services._ask(services, "svc", lambda r: Current("svc", 1, r), 0, None)
        asked = inbox.recv(timeout=0)
        forget = inbox.recv(timeout=0)
        assert isinstance(asked, Current) and isinstance(forget, Forget)
        assert forget.reply is asked.reply

    def test_the_stop_answers_those_waiting_on_a_restart(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.ended(fail(scope, 1, RuntimeError()))
        waiting = lookup(book, after=1)
        book.stop_restarts()
        assert waiting.wait(0) is None
        assert book.expire(5.0) is None and scope.respawned == []


class TestName:
    def test_the_name_is_held_while_a_restart_is_due(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        book.ended(fail(scope, 1, RuntimeError()))
        assert isinstance(spawn(book, scope, 2).refusal, DuplicateServiceError)

    def test_a_restart_refused_fails_those_waiting_on_it(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, depends_on=("y",), restart=NOW)
        book.ended(fail(scope, 1, RuntimeError()))
        y = spawn(book, scope, 2, name="y", depends_on=("svc",))
        waiting = lookup(book, after=1)
        book.expire(0.0)  # the restart would close a cycle: refused
        assert waiting.wait(0) is None
        assert isinstance(y.refusal, DependencyError)

    def test_past_the_limit_those_waiting_fail_with_the_last_error(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=RestartPolicy(max_restarts=0))
        api = spawn(book, scope, 2, name="api", depends_on=("svc",))
        crash = RuntimeError("crash")
        book.ended(fail(scope, 1, crash))
        book.expire(0.0)  # no restart allowed
        assert scope.respawned == []
        assert isinstance(api.refusal, DependencyError)
        assert api.refusal.__cause__ is crash


class TestStopping:
    def test_no_restart_is_spawned_once_the_services_stops(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=NOW)
        book.ended(fail(scope, 1, RuntimeError()))
        stop = StopSignal()
        stop.set()
        _serve(book, Chan(None), Chan(None), stop)
        assert scope.respawned == []

    def test_a_lookup_left_in_the_inbox_is_answered(self) -> None:
        inbox: Chan[Message] = Chan(None)
        reply: ChanReply[Any] = ChanReply()
        inbox.post(Current("svc", None, reply))
        stop = StopSignal()
        stop.set()
        manage(MagicMock(), inbox, Chan(None), MagicMock(), Config(), stop, MagicMock())
        assert reply.wait(0) is None


class TestRemove:
    def test_a_run_removed_is_cancelled_and_not_restarted(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=RestartPolicy(on="always", delay=0.0))
        assert remove(book).wait(0) is scope.tasks[1]
        scope.tasks[1].cancel.assert_called_once()
        book.ended(fail(scope, 1, None))
        book.expire(0.0)
        assert scope.respawned == []
        assert lookup(book).wait(0) is None

    def test_a_restart_due_is_dropped_and_the_name_let_go(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=ONCE)
        api = spawn(book, scope, 2, name="api", depends_on=("svc",))
        book.ended(fail(scope, 1, RuntimeError()))
        waiting = lookup(book, after=1)
        assert remove(book).wait(0) is None
        assert waiting.wait(0) is None
        assert isinstance(api.refusal, DependencyError)
        book.expire(5.0)
        assert scope.respawned == []
        assert spawn(book, scope, 3).let_go

    def test_a_run_not_ended_by_its_timeout_is_killed(
        self, book: Book, scope: FakeScope
    ) -> None:
        ready(book, 1, spawn(book, scope, 1))  # no start deadline due
        remove(book, timeout=5.0, now=1.0)
        assert book.expire(5.9) == 6.0
        scope.tasks[1].kill.assert_not_called()
        assert book.expire(6.0) is None
        scope.tasks[1].kill.assert_called_once()

    def test_a_run_ended_in_time_is_not_killed(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        task = scope.tasks[1]
        remove(book)
        book.ended(fail(scope, 1, None))
        assert book.expire(10.0) is None
        task.kill.assert_not_called()

    @pytest.mark.parametrize(("second", "killed_at"), [(2.0, 2.0), (9.0, 5.0)])
    def test_of_two_removals_the_earlier_kill_holds(
        self, book: Book, scope: FakeScope, second: float, killed_at: float
    ) -> None:
        spawn(book, scope, 1)
        remove(book, timeout=5.0)
        remove(book, timeout=second)
        assert book.expire(0.0) == killed_at
        book.expire(killed_at)
        scope.tasks[1].kill.assert_called_once()

    def test_kill_times_are_those_of_the_removed_runs(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        spawn(book, scope, 2, name="other")
        remove(book, timeout=5.0, now=1.0)
        assert book.kill_times() == {1: 6.0}


@pytest.mark.parametrize(
    ("given", "sent"),
    [(None, 7.0), (2.0, 2.0), (0.0, 0.0)],
    ids=["default", "given", "0"],
)
def test_remove_sends_its_timeout_to_the_manager(
    monkeypatch: pytest.MonkeyPatch, given: float | None, sent: float
) -> None:
    """The kill bound the manager is told: the given one, else Config.stop_timeout."""
    services = object.__new__(Services)  # the handle alone: no manager runs
    services._stop_timeout = Config(stop_timeout=7.0).stop_timeout
    told: list[Message] = []

    def ask(self: Services, name: str, make: Any, timeout: Any, stop: Any) -> None:
        told.append(make(ChanReply()))

    monkeypatch.setattr(Services, "_ask", ask)
    services.remove("svc", timeout=given)
    assert [(m.name, m.timeout) for m in told] == [("svc", sent)]  # type: ignore[union-attr]


class TestFactory:
    def test_each_restart_runs_a_service_the_factory_makes(
        self, book: Book, scope: FakeScope
    ) -> None:
        made: list[Service] = []

        def make() -> Service:
            made.append(stub("svc"))
            return made[-1]

        spawn(book, scope, 1, restart=NOW, make=make)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        assert [launch.service for launch in scope.launches] == made
        assert len(made) == 1

    def test_a_factory_that_raises_counts_as_a_failed_restart(
        self, book: Book, scope: FakeScope
    ) -> None:
        def make() -> Service:
            raise RuntimeError("cannot make it")

        policy = RestartPolicy(delay=0.0, max_restarts=2)
        spawn(book, scope, 1, restart=policy, make=make)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        book.expire(0.0)
        assert scope.respawned == []
        assert lookup(book).wait(0) is None  # past the limit: none will run

    def test_a_service_made_under_another_name_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=NOW, make=lambda: stub("other"))
        book.ended(fail(scope, 1, RuntimeError()))
        waiting = lookup(book, after=1)
        book.expire(0.0)
        assert scope.respawned == []
        assert waiting.wait(0) is None


class TestCount:
    def test_a_service_restarted_without_limit_keeps_restarting(
        self, book: Book, scope: FakeScope
    ) -> None:
        # Past ~1024 restarts counted, an unbounded backoff power overflows
        spawn(book, scope, 1, restart=RestartPolicy(delay=0.0, max_restarts=None))
        task_id = 1
        for n in range(1, 1101):
            book.ended(fail(scope, task_id, RuntimeError()))
            book.expire(float(n))
            task_id, _ = scope.respawned[-1]
        assert len(scope.respawned) == 1100

    def test_a_service_given_up_on_counts_from_0_when_spawned_again(
        self, book: Book, scope: FakeScope
    ) -> None:
        once = RestartPolicy(delay=0.0, max_restarts=1)
        spawn(book, scope, 1, restart=once)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        ((task_id, _),) = scope.respawned
        book.ended(fail(scope, task_id, RuntimeError()))
        book.expire(1.0)  # past the limit: given up
        spawn(book, scope, 2, restart=once)
        book.ended(fail(scope, 2, RuntimeError()))
        book.expire(2.0)
        assert len(scope.respawned) == 2

    def test_a_name_spawned_again_before_its_old_end_counts_from_0(
        self, book: Book, scope: FakeScope
    ) -> None:
        once = RestartPolicy(delay=0.0, max_restarts=1)
        spawn(book, scope, 1, restart=once)
        book.ended(fail(scope, 1, RuntimeError()))
        book.expire(0.0)
        ((old, _),) = scope.respawned
        old_end = fail(scope, old, None)  # cancelled, its end yet to come here
        thrice = RestartPolicy(delay=0.0, max_restarts=3)
        spawn(book, scope, 2, restart=thrice)
        book.ended(old_end)
        task_id = 2
        for n in range(1, 5):  # 3 restarted, the 4th given up on
            book.ended(fail(scope, task_id, RuntimeError()))
            book.expire(float(n))
            task_id, _ = scope.respawned[-1]
        assert len(scope.respawned) == 1 + 3

    def test_a_factory_making_no_service_is_refused(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1, restart=NOW, make=lambda: object())  # type: ignore[arg-type,return-value]
        book.ended(fail(scope, 1, RuntimeError()))
        waiting = lookup(book, after=1)
        book.expire(0.0)
        assert scope.respawned == []
        assert waiting.wait(0) is None
