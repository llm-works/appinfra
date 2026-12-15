# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The stop of a Services: its services in reverse dependency order, each
killed once it has had its share of the stop timeout."""

from __future__ import annotations

import graphlib
import heapq
import time
from collections.abc import Callable
from typing import Any

from ..runtime import Chan, Scope, TaskDone
from .book import Book


def stop_all(
    book: Book, ends: Chan[TaskDone], scope: Scope[Any], timeout: float
) -> None:
    """Stop the services in dependency order within *timeout* seconds, then
    close the scope with what is left of them: its close stops the rest, a
    spawn not taken or a task a run spawned, and kills what outlasts it,
    whatever the ordered stop raised."""
    deadline = time.monotonic() + timeout
    with scope:  # made with no timeout of its own: leaving kills what is left
        try:
            stop_in_order(
                book,
                scope,
                deadline,
                lambda wait: ends.recv(timeout=wait),
                time.monotonic,
            )
        finally:
            scope.close(max(0.0, deadline - time.monotonic()))


def stop_in_order(
    book: Book,
    scope: Scope[Any],
    deadline: float,
    recv: Callable[[float], TaskDone],
    clock: Callable[[], float],
) -> None:
    """Cancel each run taken once every run depending on it has ended, and
    kill it once it has had its share of the time left to *deadline*: an
    equal one with each level of runs it depends on, all of it for one that
    depends on none. A kill counts as its end. *recv* takes the next end
    within a timeout; *clock* tells the time."""
    order = book.stop_order()
    heights = book.heights()
    due = _Due()
    while order.is_active():
        now = clock()
        left = max(0.0, deadline - now)
        if _cancel_ready(order, scope, due, heights, left, now) or _kill_due(
            order, scope, due, now
        ):
            continue  # one is done: what it used may be next
        first = due.first()
        if first is None:
            return  # nothing to wait for: cannot happen without a cycle
        try:
            done = recv(max(0.0, first - now))
        except TimeoutError:
            continue
        book.ended(done)
        if due.drop(done.task_id):
            order.done(done.task_id)


class _Due:
    """The runs cancelled and not ended, by task id: when to kill each. The
    first deadline and those past are found without a scan of them all."""

    def __init__(self) -> None:
        self._at: dict[int, float] = {}
        # (deadline, task id) of each run added; one dropped stays until
        # it comes first, then is let go
        self._heap: list[tuple[float, int]] = []

    def add(self, task_id: int, at: float) -> None:
        self._at[task_id] = at
        heapq.heappush(self._heap, (at, task_id))

    def drop(self, task_id: int) -> bool:
        """Drop *task_id*'s deadline; True if it had one."""
        return self._at.pop(task_id, None) is not None

    def first(self) -> float | None:
        """The earliest deadline, if any."""
        heap = self._heap
        while heap and self._at.get(heap[0][1]) != heap[0][0]:
            heapq.heappop(heap)  # dropped
        return heap[0][0] if heap else None

    def past(self, now: float) -> list[int]:
        """Drop and return the runs whose deadline is *now* or earlier."""
        over: list[int] = []
        while (first := self.first()) is not None and first <= now:
            _, task_id = heapq.heappop(self._heap)
            del self._at[task_id]
            over.append(task_id)
        return over


def _cancel_ready(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: _Due,
    heights: dict[int, int],
    left: float,
    now: float,
) -> bool:
    """Cancel each run *order* has ready to stop, due to be killed once its
    share of the *left* seconds has passed; True if one of them had ended
    already, and is done in *order*."""
    freed = False
    for task_id in order.get_ready():
        task = scope.task(task_id)
        if task is None:  # ended: its end, if still to come, is not waited for
            order.done(task_id)
            freed = True
        else:
            due.add(task_id, now + left / (heights[task_id] + 1))
            task.cancel()
    return freed


def _kill_due(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: _Due,
    now: float,
) -> bool:
    """Kill each run past its share, and have it done in *order*; True if
    one was."""
    over = due.past(now)
    for task_id in over:
        task = scope.task(task_id)
        if task is not None:
            task.kill()
        order.done(task_id)
    return bool(over)
