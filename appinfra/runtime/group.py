# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together, at most so many at
once, the first failure cancelling the rest."""

from __future__ import annotations

import functools
import math
import threading
from collections.abc import Callable, Generator
from typing import Any

from .chan.deadline import deadline_in, time_left
from .core.gate import gated_spawn
from .core.task import H, Spawner, Target, Task, _checked_spawner
from .pool import Pool
from .scope import Scope


class Group:
    """Tasks spawned together: wait(), or ``await group`` in a coroutine,
    waits for all and gives their results in spawn order. At most *limit* run
    at once, as through a Pool: spawn() never waits. The first task to fail
    cancels the others, and the wait raises its error once all have ended.

    Each task is the spawner's own, returned by spawn(): in a Scope of
    this_task(), a stop of the calling task stops them. A group keeps its
    tasks until it is dropped: it is for a batch; a Pool, which keeps nothing,
    for a stream.

    Example:
        g = Group(this_task(), limit=8)
        for name in names:
            g.spawn(lookup, name)
        versions = g.wait()
    """

    def __init__(
        self, spawner: Spawner, limit: int | None = None, *, name: str | None = None
    ) -> None:
        """A group on *spawner* (a Runtime, this_task(), a Scheduler, a Pool
        or an After); *limit* None is no limit, *name* the default name of its
        tasks."""
        on = _checked_spawner(spawner)
        self._spawner = on if limit is None else Pool(on, limit)
        self._name = name
        self._lock = threading.Lock()  # guards the two below
        self._tasks: list[Task] = []
        self._failed: Task | None = None  # the first task to fail

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[H] | None = None,
    ) -> H:
        """Spawn *fn*(*args*) in the group; with a limit, it runs once it has
        a slot.

        Raises:
            RuntimeError: Once a task of the group has failed; and for a
                spawner that spawned the task on another thread, which
                does not join the group.
            PoolFullError: If the spawner is a Pool that is full, and the
                group has no limit: the group goes on without the task.
        """
        self._check()
        # Its gate before the pool's: the task joins the group before it runs,
        # so its failure is recorded before its slot launches the next
        return gated_spawn(
            self._join,
            lambda: self._spawner.spawn(
                fn,
                *args,
                name=name or self._name,
                target=target,
                derive_lg=derive_lg,
                scope=scope,
            ),
            holds=False,
        )

    def _join(self, task: Task, go: Callable[[], None]) -> None:
        """The group's gate: *task* joins the group, then runs."""
        self._add(task)
        go()

    def wait(self, timeout: float | None = None) -> list[Any]:
        """Wait up to *timeout* seconds for every task to end. As Task.wait(),
        it does not watch the caller's stop: in a Scope of this_task() that
        stop reaches the tasks, and the wait gives what they end with.

        Returns:
            Each task's result, in spawn order.

        Raises:
            TimeoutError: If a task is still running after *timeout*.
            RuntimeError: On an event loop's thread while a task runs.
            BaseException: The first error of a task that failed; else a
                stopped task's StoppedError, or a lost one's TaskLostError.
        """
        deadline = deadline_in(timeout)
        joined = 0
        while True:
            tasks, failed = self._snapshot()
            if joined == len(tasks):  # none spawned meanwhile
                if failed is not None:
                    # Raises its error. Seen from its end hook, it is marked
                    # ended right after: the wait is that short
                    failed.wait()
                return self._results(tasks)
            for task in tasks[joined:]:
                if not task.join(time_left(deadline)):
                    raise TimeoutError("a task of the group is still running")
            joined = len(tasks)

    def __await__(self) -> Generator[Any, None, list[Any]]:
        """``await group``: wait(), on any event loop, which runs meanwhile."""
        return self._awaited().__await__()

    async def _awaited(self) -> list[Any]:
        """wait() without a timeout, awaiting each task."""
        joined = 0
        while True:
            tasks, failed = self._snapshot()
            if joined == len(tasks):
                if failed is not None:
                    await failed  # raises its error, as wait() does
                return self._results(tasks)
            for task in tasks[joined:]:
                await task.ajoin()
            joined = len(tasks)

    def _check(self) -> None:
        """Refuse a spawn once a task has failed."""
        if self._first_failed() is not None:
            raise RuntimeError("the group has failed: it takes no more tasks")

    def _first_failed(self) -> Task | None:
        """The first task of the group to fail, None while none has."""
        with self._lock:
            return self._failed

    def _add(self, task: Task) -> None:
        """Take *task* into the group; cancelled if the group failed meanwhile."""
        with self._lock:
            self._tasks.append(task)
        # At once, if it has ended; a failure from now on cancels this one too
        task._when_ended(functools.partial(self._ended, task))
        if self._first_failed() is not None:
            task.cancel(math.inf)

    def _ended(self, task: Task) -> None:
        """A task's end hook: its failure cancels the others; neither blocks nor raises."""
        if task.lost or not task._failed():  # lost, it may have raised since
            return
        with self._lock:
            # A later failure has none to cancel: the first cancelled the tasks
            # spawned until then, and _add() cancels those spawned after
            if self._failed is not None:
                return
            self._failed = task
            others = [each for each in self._tasks if each is not task]
        # Latest first: a pool launches its pending tasks in spawn order, so each
        # is cancelled before a running one frees its slot. No deadline: the
        # group's wait decides how long they have
        for each in reversed(others):
            each.cancel(math.inf)

    def _snapshot(self) -> tuple[list[Task], Task | None]:
        """The tasks spawned so far, in spawn order, and the first to fail."""
        # Read together: a task joins the list before its end hook can record
        # it, so the failed task is always one of the tasks returned
        with self._lock:
            return list(self._tasks), self._failed

    def _results(self, tasks: list[Task]) -> list[Any]:
        """The results of *tasks*, all ended and none failed."""
        return [task.wait(0) for task in tasks]
