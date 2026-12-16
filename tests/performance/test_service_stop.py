# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The ordered stop of a Services at scale: the work per end it takes stays
bounded as the services grow, on fakes that end each run at its cancel."""

from __future__ import annotations

import collections
import time
from unittest.mock import MagicMock

from appinfra.runtime import TaskDone
from appinfra.service.book import Book
from appinfra.service.messages import Started
from appinfra.service.stop import stop_in_order
from tests.helpers.book import Run, told
from tests.helpers.perf import times_under

# Services stopped: enough that work per end growing with them shows
SERVICES = 20_000
# Seconds the stop may take: a few tenths with work per end bounded, near
# a minute with work per end growing with the services
CEILING = 3.0


class Task:
    """A service's task as the stop handles it: its cancel ends it at once."""

    def __init__(self, task_id: int, ends: collections.deque[TaskDone]) -> None:
        self.id = task_id
        self._ends = ends
        self.cancels = 0

    def cancel(self) -> None:
        self.cancels += 1
        self._ends.append(TaskDone(self.id, f"svc-{self.id}", None, None))

    def kill(self) -> None:
        raise AssertionError(f"task {self.id} killed")


class Scope:
    """The tasks still alive, ended as their ends are taken."""

    def __init__(self) -> None:
        self.ends: collections.deque[TaskDone] = collections.deque()
        self.tasks = {i: Task(i, self.ends) for i in range(1, SERVICES + 1)}
        self.alive = dict(self.tasks)

    def task(self, task_id: int) -> Task | None:
        return self.alive.get(task_id)

    def recv(self, timeout: float) -> TaskDone:
        # Each cancel queues its end: on a frozen clock, a wait for one that
        # is not there would never end
        if not self.ends:
            raise AssertionError("no end queued: a cancel was lost or never made")
        done = self.ends.popleft()
        del self.alive[done.task_id]
        return done


def book_of(scope: Scope) -> Book:
    """A Book holding a run, started, for each task of *scope*."""
    book = Book(MagicMock(), scope, start_timeout=10.0, respawn=MagicMock())  # type: ignore[arg-type]
    for task_id in scope.tasks:
        book.spawned(told(task_id, f"svc-{task_id}", (), Run()), 0.0)
        book.started(Started(task_id), 0.0)
    return book


def stop_time() -> tuple[float]:
    """Seconds the ordered stop of SERVICES independent runs takes."""
    scope = Scope()
    book = book_of(scope)
    began = time.perf_counter()
    stop_in_order(book, scope, 30.0, scope.recv, lambda: 0.0)  # type: ignore[arg-type]
    took = time.perf_counter() - began
    assert all(task.cancels == 1 for task in scope.tasks.values())
    assert not scope.alive
    return (took,)


def test_the_stop_takes_bounded_work_per_end() -> None:
    (took,) = times_under(CEILING, stop_time)
    print(f"\nordered stop of {SERVICES:,} services: {took:.2f}s")
    assert took < CEILING, f"{took:.1f}s for {SERVICES:,} services"
