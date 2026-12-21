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
    """End restarts, stop the services in order within *timeout* seconds, then
    cancel the scope and wait for what is left."""
    deadline = time.monotonic() + timeout
    with scope:  # leaving waits: the cancel below kills what is left by then
        try:
            book.stop_restarts()
            stop_in_order(
                book,
                scope,
                deadline,
                lambda wait: ends.recv(timeout=wait),
                time.monotonic,
            )
        finally:
            scope.cancel(max(0.0, deadline - time.monotonic()))


def stop_in_order(
    book: Book,
    scope: Scope[Any],
    deadline: float,
    recv: Callable[[float], TaskDone],
    clock: Callable[[], float],
) -> None:
    """Cancel each run after those depending on it; kill it past its share."""
    order = book.stop_order()
    shares = _Shares(book.heights(), book.kill_times())
    due = _Due()
    while order.is_active():
        now = clock()
        left = max(0.0, deadline - now)
        if _cancel_ready(order, scope, due, shares, left, now) or _kill_due(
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
    """When to kill each run cancelled and not ended, by task id."""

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


class _Shares:
    """When each run is killed, cancelled as the stop has *left* seconds."""

    def __init__(self, heights: dict[int, int], kill_times: dict[int, float]) -> None:
        self._heights = heights
        self._kill_times = kill_times  # of the runs removed before the stop

    def kill_at(self, task_id: int, left: float, now: float) -> float:
        """The end of its share: the time left, split equally with each level
        below it; a removal's kill time if earlier."""
        at = now + left / (self._heights[task_id] + 1)
        return min(at, self._kill_times.get(task_id, at))


def _cancel_ready(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: _Due,
    shares: _Shares,
    left: float,
    now: float,
) -> bool:
    """Cancel each run *order* has ready, due a kill; True if one had ended."""
    freed = False
    for task_id in order.get_ready():
        task = scope.task(task_id)
        if task is None:  # ended: its end, if still to come, is not waited for
            order.done(task_id)
            freed = True
        else:
            due.add(task_id, shares.kill_at(task_id, left, now))
            task.cancel()
    return freed


def _kill_due(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: _Due,
    now: float,
) -> bool:
    """Kill each run past its share, done in *order*; True if one was."""
    over = due.past(now)
    for task_id in over:
        task = scope.task(task_id)
        if task is not None:
            task.kill()
        order.done(task_id)
    return bool(over)
