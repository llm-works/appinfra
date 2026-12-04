# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together, at most so many at
once, the first failure cancelling the rest."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable, Generator
from typing import Any

from .core.task import Spawner, Task
from .pool import Pool


class Group:
    """Tasks spawned together: wait(), or ``await group`` in a coroutine,
    waits for all and gives their results in spawn order. At most *limit* run
    at once, as through a Pool. The first task to fail cancels the others,
    and the wait raises its error once all have ended.

    Each task is the spawner's own, returned by spawn(): on this_task(), a
    stop of the calling task stops them.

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
        self._pool = None if limit is None else Pool(spawner, limit)
        self._name = name
        self._lock = threading.Lock()  # guards the two below
        self._tasks: list[Task] = []
        self._error: BaseException | None = None  # the first task's to fail

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Spawn *fn*(*args*) in the group, waiting while *limit* tasks run.

        Raises:
            RuntimeError: Once a task of the group has failed; and, with a
                limit, on an event loop's thread: aspawn() is for there.
        """
        self._check()
        gate = self._spawner if self._pool is None else self._pool
        return self._add(
            gate.spawn(
                fn,
                *args,
                name=name or self._name,
                process=process,
                derive_lg=derive_lg,
            )
        )

    async def aspawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """spawn() for a coroutine, on any event loop."""
        self._check()
        name = name or self._name
        if self._pool is None:
            task = self._spawner.spawn(
                fn, *args, name=name, process=process, derive_lg=derive_lg
            )
        else:
            task = await self._pool.aspawn(
                fn, *args, name=name, process=process, derive_lg=derive_lg
            )
        return self._add(task)

    def try_spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task | None:
        """spawn(), unless *limit* tasks run: then None, at once. It never waits."""
        self._check()
        name = name or self._name
        if self._pool is None:
            return self._add(
                self._spawner.spawn(
                    fn, *args, name=name, process=process, derive_lg=derive_lg
                )
            )
        task = self._pool.try_spawn(
            fn, *args, name=name, process=process, derive_lg=derive_lg
        )
        return None if task is None else self._add(task)

    def wait(self, timeout: float | None = None) -> list[Any]:
        """Wait up to *timeout* seconds for every task to end.

        Returns:
            Each task's result, in spawn order.

        Raises:
            TimeoutError: If a task is still running after *timeout*.
            RuntimeError: On an event loop's thread while a task runs.
            BaseException: The first task's error; else a stopped task's
                StoppedError.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        joined = 0
        while True:
            tasks = self._snapshot()
            if joined == len(tasks):  # none spawned meanwhile
                return self._results(tasks)
            for task in tasks[joined:]:
                rest = None if deadline is None else deadline - time.monotonic()
                if not task.join(None if rest is None else max(0.0, rest)):
                    raise TimeoutError("a task of the group is still running")
            joined = len(tasks)

    def __await__(self) -> Generator[Any, None, list[Any]]:
        """``await group``: wait(), on any event loop, which runs meanwhile."""
        return self._awaited().__await__()

    async def _awaited(self) -> list[Any]:
        """wait() without a timeout, awaiting each task."""
        joined = 0
        while True:
            tasks = self._snapshot()
            if joined == len(tasks):
                return self._results(tasks)
            for task in tasks[joined:]:
                await task.ajoin()
            joined = len(tasks)

    def _check(self) -> None:
        """Refuse a spawn once a task has failed."""
        with self._lock:
            error = self._error
        if error is not None:
            raise RuntimeError("the group has failed: it takes no more tasks")

    def _add(self, task: Task) -> Task:
        """Take *task* into the group; cancelled if the group failed meanwhile."""
        with self._lock:
            self._tasks.append(task)
        # At once, if it has ended; a failure from now on cancels this one too
        task._when_ended(functools.partial(self._ended, task))
        with self._lock:
            failed = self._error is not None
        if failed:
            task.cancel()
        return task

    def _ended(self, task: Task) -> None:
        """A task's end hook: its failure cancels the others; neither blocks nor raises."""
        error = task._t.exception  # Private: what it raised, None if it did not
        if error is None:
            return
        with self._lock:
            if self._error is None:
                self._error = error
            others = [each for each in self._tasks if each is not task]
        for each in others:
            each.cancel()

    def _snapshot(self) -> list[Task]:
        """The tasks spawned so far, in spawn order."""
        with self._lock:
            return list(self._tasks)

    def _results(self, tasks: list[Task]) -> list[Any]:
        """The results of *tasks*, all ended; or raise the group's first error."""
        with self._lock:
            error = self._error
        if error is not None:
            raise error
        return [task.wait(0) for task in tasks]
