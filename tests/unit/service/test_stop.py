# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The stop of a Services, on a fake clock: reverse dependency order, each
run's share of the stop timeout, and the scope's cancel whatever happens."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan, ChanReply, StopSignal, TaskDone
from appinfra.service import Config
from appinfra.service.book import Book
from appinfra.service.manager import manage
from appinfra.service.messages import Remove
from appinfra.service.stop import stop_in_order
from tests.helpers.book import FakeScope, spawn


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
        stop_in_order(
            book,
            self._scope,  # type: ignore[arg-type]
            self.now + timeout,
            self.recv,
            self.clock,
        )


def chain(book: Book, scope: FakeScope) -> None:
    """db (1) <- api (2) <- web (3): web depends on api, api on db."""
    spawn(book, scope, 1, name="db")
    spawn(book, scope, 2, name="api", depends_on=("db",))
    spawn(book, scope, 3, name="web", depends_on=("api",))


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


class TestRemoved:
    """Runs removed before the stop, each cancelled with a kill time."""

    def test_one_is_killed_at_its_kill_time_without_waiting_for_its_users(
        self, book: Book, scope: FakeScope
    ) -> None:
        chain(book, scope)
        ends = Ends(scope)
        ends.stops_after(3, None)
        ends.stops_after(2, None)
        ends.stops_after(1, 1.0)
        book.remove(Remove("api", 5.0, ChanReply()), 0.0)
        ends.stop(book, 30.0)
        # Its share would be 15s, and in stop order it would wait for web till
        # 10s: its kill time comes first
        assert ends.killed == [(5.0, 2), (10.0, 3)]
        assert (5.0, 1) in ends.cancelled  # db, freed by api's kill

    def test_its_share_holds_if_earlier_than_its_kill_time(
        self, book: Book, scope: FakeScope
    ) -> None:
        spawn(book, scope, 1)
        ends = Ends(scope)
        ends.stops_after(1, None)
        book.remove(Remove("svc", 50.0, ChanReply()), 0.0)
        ends.stop(book, 30.0)
        assert ends.killed == [(30.0, 1)]


def test_the_scope_is_cancelled_whatever_the_ordered_stop_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: Book) -> None:
        raise RuntimeError("stop order")

    monkeypatch.setattr(Book, "stop_order", broken)
    scope = MagicMock()
    stop = StopSignal()
    stop.set()  # the Services is stopping: the serve loop returns at once
    with pytest.raises(RuntimeError, match="stop order"):
        manage(MagicMock(), Chan(None), Chan(None), scope, Config(), stop, MagicMock())
    scope.cancel.assert_called_once()
    scope.__exit__.assert_called_once()  # it waits for what the cancel kills


def test_the_scope_is_cancelled_whatever_the_end_of_restarts_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: Book) -> None:
        raise RuntimeError("restarts")

    monkeypatch.setattr(Book, "stop_restarts", broken)
    scope = MagicMock()
    stop = StopSignal()
    stop.set()
    with pytest.raises(RuntimeError, match="restarts"):
        manage(MagicMock(), Chan(None), Chan(None), scope, Config(), stop, MagicMock())
    scope.cancel.assert_called_once()
