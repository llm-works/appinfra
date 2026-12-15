# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The stop of a Services: its services in reverse dependency order, each
killed once it has had its share of the stop timeout."""

from __future__ import annotations

import graphlib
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
    due: dict[int, float] = {}  # cancelled, by task id: when to kill it
    while order.is_active():
        now = clock()
        left = max(0.0, deadline - now)
        shares = {task_id: left / (h + 1) for task_id, h in heights.items()}
        if _cancel_ready(order, scope, due, shares, now) or _kill_due(
            order, scope, due, now
        ):
            continue  # one is done: what it used may be next
        if not due:
            return  # nothing to wait for: cannot happen without a cycle
        try:
            done = recv(max(0.0, min(due.values()) - now))
        except TimeoutError:
            continue
        book.ended(done)
        if due.pop(done.task_id, None) is not None:
            order.done(done.task_id)


def _cancel_ready(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: dict[int, float],
    shares: dict[int, float],
    now: float,
) -> bool:
    """Cancel each run *order* has ready to stop, due to be killed once its
    share of the time left has passed; True if one of them had ended already,
    and is done in *order*."""
    freed = False
    for task_id in order.get_ready():
        task = scope.task(task_id)
        if task is None:  # ended: its end, if still to come, is not waited for
            order.done(task_id)
            freed = True
        else:
            due[task_id] = now + shares[task_id]
            task.cancel()
    return freed


def _kill_due(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: dict[int, float],
    now: float,
) -> bool:
    """Kill each run past its share, and have it done in *order*; True if
    one was."""
    over = [task_id for task_id, at in due.items() if at <= now]
    for task_id in over:
        del due[task_id]
        task = scope.task(task_id)
        if task is not None:
            task.kill()
        order.done(task_id)
    return bool(over)
