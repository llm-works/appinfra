# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The stop of a Services at scale: the work per end its book takes stays
bounded as the services grow, each finalizing after those depending on it."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

from appinfra.runtime import TaskDone
from appinfra.service.book import Book
from appinfra.service.messages import Finalizing, Ready, Started
from tests.helpers.book import Run, told
from tests.helpers.perf import times_under

# Services stopped: enough that work per end growing with them shows
SERVICES = 20_000
# Seconds the stop may take: a few tenths with work per end bounded, near
# a minute with work per end growing with the services
CEILING = 3.0


class Reply:
    """A run's wait to finalize, as the book answers it."""

    def __init__(self) -> None:
        self.answered = False

    def answer(self, value: None) -> None:
        self.answered = True


class Scope:
    """The tasks still alive, by id."""

    def __init__(self) -> None:
        self.alive = dict.fromkeys(range(1, SERVICES + 1), MagicMock())

    def task(self, task_id: int) -> MagicMock | None:
        return self.alive.get(task_id)


def book_of(scope: Scope) -> Book:
    """A Book holding a run, started, for each task of *scope*: the first
    one's service, and the others depending on it."""
    book = Book(MagicMock(), scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
    for task_id in scope.alive:
        depends_on = ("svc-1",) if task_id > 1 else ()
        book.spawned(told(task_id, f"svc-{task_id}", depends_on, Run()), 0.0)
        book.started(Started(task_id), 0.0)
        if task_id == 1:
            book.ready(Ready(1))  # lets each dependent go at its spawn
    return book


def stop_time() -> tuple[float]:
    """Seconds the book takes over the stop of SERVICES runs, all but one
    depending on the first."""
    scope = Scope()
    book = book_of(scope)
    began = time.perf_counter()
    book.stop_restarts()
    replies = {task_id: Reply() for task_id in scope.alive}
    for task_id, reply in replies.items():
        book.finalizing(Finalizing(task_id, reply))  # type: ignore[arg-type]
    assert not replies[1].answered  # the others depend on it
    for task_id in range(SERVICES, 0, -1):
        assert replies[task_id].answered
        del scope.alive[task_id]
        book.ended(TaskDone(task_id, f"svc-{task_id}", None, None))
    took = time.perf_counter() - began
    assert not book.running()
    return (took,)


def test_the_stop_takes_bounded_work_per_end() -> None:
    (took,) = times_under(CEILING, stop_time)
    print(f"\nstop of {SERVICES:,} services: {took:.2f}s")
    assert took < CEILING, f"{took:.1f}s for {SERVICES:,} services"
