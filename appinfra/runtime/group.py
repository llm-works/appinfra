# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together, at most so many at
once, the first failure cancelling the rest."""

from __future__ import annotations

import functools
import threading
from collections.abc import Callable, Generator
from typing import Any

from .core.task import Spawner, Target, Task
from .deadline import _deadline, _left
from .pool import Pool


class Group:
    """Tasks spawned together: wait(), or ``await group`` in a coroutine,
    waits for all and gives their results in spawn order. At most *limit* run
    at once, as through a Pool. The first task to fail cancels the others,
    and the wait raises its error once all have ended.

    Each task is the spawner's own, returned by spawn(): on a Scope of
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
        """A group on *spawner* (a Runtime, this_task() or a Scheduler);
        *limit* None is no limit, *name* the default name of its tasks."""
        self._spawner = spawner
        # Checked once the slot is taken: a spawn() that waited for one while
        # a task failed is refused, and the pool takes the slot back. The task
        # joins the group there, so its end records a failure before the pool
        # frees its slot and wakes the next spawn()
        self._pool = None if limit is None else Pool(_Checked(self), limit)
        self._name = name
        self._lock = threading.Lock()  # guards the two below
        self._tasks: list[Task] = []
        self._failed: Task | None = None  # the first task to fail

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        target: Target = Target.LOCAL,
        derive_lg: str | None = None,
    ) -> Task:
        """Spawn *fn*(*args*) in the group, waiting while *limit* tasks run.

        Raises:
            RuntimeError: Once a task of the group has failed; and, with a
                limit, on an event loop's thread: aspawn() is for there.
            StoppedError: With a limit, if the calling task is told to stop
                while waiting for a slot.
        """
        self._check()
        name = name or self._name
        if self._pool is None:
            return self._add(
                self._spawner.spawn(
                    fn,
                    *args,
                    name=name,
                    target=target,
                    derive_lg=derive_lg,
                )
            )
        return self._pool.spawn(  # joins the group in _Checked
            fn, *args, name=name, target=target, derive_lg=derive_lg
        )

    async def aspawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        target: Target = Target.LOCAL,
        derive_lg: str | None = None,
    ) -> Task:
        """spawn() for a coroutine, on any event loop.

        Raises:
            RuntimeError: Once a task of the group has failed.
            StoppedError: With a limit, if the calling task is told to stop
                while waiting for a slot.
        """
        self._check()
        name = name or self._name
        if self._pool is None:
            return self._add(
                self._spawner.spawn(
                    fn,
                    *args,
                    name=name,
                    target=target,
                    derive_lg=derive_lg,
                )
            )
        return await self._pool.aspawn(  # joins the group in _Checked
            fn, *args, name=name, target=target, derive_lg=derive_lg
        )

    def try_spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        target: Target = Target.LOCAL,
        derive_lg: str | None = None,
    ) -> Task | None:
        """spawn(), unless *limit* tasks run: then None, at once. It never waits."""
        self._check()
        name = name or self._name
        if self._pool is None:
            return self._add(
                self._spawner.spawn(
                    fn,
                    *args,
                    name=name,
                    target=target,
                    derive_lg=derive_lg,
                )
            )
        return self._pool.try_spawn(  # joins the group in _Checked
            fn, *args, name=name, target=target, derive_lg=derive_lg
        )

    def wait(self, timeout: float | None = None) -> list[Any]:
        """Wait up to *timeout* seconds for every task to end. As Task.wait(),
        it does not watch the caller's stop: on a Scope of this_task() that
        stop reaches the tasks, and the wait gives what they end with.

        Returns:
            Each task's result, in spawn order.

        Raises:
            TimeoutError: If a task is still running after *timeout*.
            RuntimeError: On an event loop's thread while a task runs.
            BaseException: The first error of a task that failed; else a
                stopped task's StoppedError, or a lost one's TaskLostError.
        """
        deadline = _deadline(timeout)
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
                if not task.join(_left(deadline)):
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

    def _add(self, task: Task) -> Task:
        """Take *task* into the group; cancelled if the group failed meanwhile."""
        with self._lock:
            self._tasks.append(task)
        # At once, if it has ended; a failure from now on cancels this one too
        task._when_ended(functools.partial(self._ended, task))
        if self._first_failed() is not None:
            task.cancel()
        return task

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
        for each in others:
            each.cancel()

    def _snapshot(self) -> tuple[list[Task], Task | None]:
        """The tasks spawned so far, in spawn order, and the first to fail."""
        # Read together: a task joins the list before its end hook can record
        # it, so the failed task is always one of the tasks returned
        with self._lock:
            return list(self._tasks), self._failed

    def _results(self, tasks: list[Task]) -> list[Any]:
        """The results of *tasks*, all ended and none failed."""
        return [task.wait(0) for task in tasks]


class _Checked:
    """A group's spawner as its Pool sees it: refuses once the group has failed."""

    __slots__ = ("_group",)

    def __init__(self, group: Group) -> None:
        self._group = group

    def spawn(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Task:
        """The spawner's spawn(), unless a task of the group has failed; the
        task joins the group before the pool sees it."""
        self._group._check()
        return self._group._add(self._group._spawner.spawn(fn, *args, **kwargs))
