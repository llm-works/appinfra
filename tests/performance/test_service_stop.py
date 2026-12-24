# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The stop of a Services at scale: the work per service, for the order a
cancel gives them and as each ends, stays bounded as they grow."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from appinfra.runtime import TaskDone, TaskState
from appinfra.service.book import Book
from appinfra.service.messages import Ready
from tests.helpers.book import Run, cancel, told
from tests.helpers.perf import times_under

# Services stopped: enough that work per service growing with them shows
SERVICES = 20_000
# Seconds the stop may take: a few tenths with work per service bounded, near
# a minute with work per service growing with them
CEILING = 3.0


class Scope:
    """The tasks still alive, by id."""

    def __init__(self) -> None:
        ids = range(1, SERVICES + 1)
        done = TaskState.SUCCEEDED  # as the Book reads it, once each has ended
        self.alive = {i: SimpleNamespace(id=i, state=done) for i in ids}

    def task(self, task_id: int) -> SimpleNamespace | None:
        return self.alive.get(task_id)


def book_of(scope: Scope) -> Book:
    """A Book holding a run for each task of *scope*: the first one's
    service, and the others depending on it."""
    book = Book(MagicMock(), scope, respawn=MagicMock())  # type: ignore[arg-type]
    for task_id in scope.alive:
        depends_on = ("svc-1",) if task_id > 1 else ()
        book.spawned(told(task_id, f"svc-{task_id}", depends_on, Run()))
        if task_id == 1:
            book.ready(Ready(1))  # lets each dependent go at its spawn
    return book


def stop_time() -> tuple[float]:
    """Seconds the stop of SERVICES runs takes, all but one depending on the
    first, without the runtime's own part."""
    scope = Scope()
    book = book_of(scope)
    began = time.perf_counter()
    came = cancel(book, scope)
    assert len(came.held) == SERVICES and len(came.told) == SERVICES - 1
    for task_id in range(SERVICES, 0, -1):
        del scope.alive[task_id]
        book.ended(TaskDone(task_id, f"svc-{task_id}", None, None))
    took = time.perf_counter() - began
    assert not book.running()
    return (took,)


def test_the_stop_takes_bounded_work_per_service() -> None:
    (took,) = times_under(CEILING, stop_time)
    print(f"\nstop of {SERVICES:,} services: {took:.2f}s")
    assert took < CEILING, f"{took:.1f}s for {SERVICES:,} services"
