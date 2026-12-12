# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns, holding one of its *limit*
slots for each running task spawned through it."""

from __future__ import annotations

import collections
import contextlib
import threading
from collections.abc import Callable
from typing import Any

from .chan import Chan
from .core.gate import gated, ungated
from .core.task import Spawner, SpawnsFor, Target, Task, TaskContext, TaskDone

# The fewest pending entries at which the ended ones are dropped
_COMPACT_MIN = 64


class Pool:
    """At most *limit* of the tasks spawned through it run at once. spawn()
    never waits: a task past the limit is pending, and launched in spawn
    order as a slot frees. The task is the spawner's, returned unchanged; it
    holds its slot until it has ended, however it ends, a lost one until its
    function returns. A pending task that is cancelled or killed ends
    without its call and without waiting for a slot.

    Example:
        pool = Pool(this_task(), limit=8)
        tasks = [pool.spawn(fetch, url) for url in urls]
        pages = [task.wait() for task in tasks]
    """

    def __init__(self, spawner: Spawner, limit: int) -> None:
        """A pool of *limit* slots in front of *spawner*: a Runtime,
        this_task(), a Scheduler or a Scope.

        Raises:
            TypeError: If *limit* is not an int; a bool is none.
            ValueError: If it is below 1.
        """
        if type(limit) is not int:
            raise TypeError(f"limit must be an int, not {limit!r}")
        if limit < 1:
            raise ValueError(f"limit must be 1 or more, not {limit}")
        self._spawner = spawner
        self._lock = threading.Lock()  # guards everything below
        self._free = limit  # slots free: none while a task is pending
        # Pending tasks, in spawn order, each with what launches it
        self._pending: collections.deque[tuple[Task, Callable[[], None]]] = (
            collections.deque()
        )
        # The length at which ended ones are dropped from _pending
        self._compact_at = _COMPACT_MIN
        self._returned = 0  # slots given back, not yet passed on
        self._passing = False  # a thread passes them on

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> Task:
        """Spawn *fn*(*args*) on the spawner, as its spawn() does; the task
        runs once it has a slot.

        Raises:
            RuntimeError: As the spawner's spawn(); and for a spawner that
                spawned the task on another thread, which no slot bounds.
        """
        with gated(self._take_slot) as spawned:
            spawned.task = self._spawner.spawn(
                fn, *args, name=name, done=done, target=target, derive_lg=derive_lg
            )
        return spawned.task

    def _spawn_for(
        self,
        spawner: Spawner,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """spawn(), for a task whose this_task() spawns through *spawner*: a
        Scope on the pool. The rest: as SpawnsFor._spawn_for()."""
        on, from_task = self._spawner, False
        if isinstance(on, TaskContext) and on._spawner is not None:
            on, from_task = on._spawner, True
        # This pool's gate; through this_task(), none of a Pool under its scope
        with (
            gated(self._take_slot) as spawned,
            ungated() if from_task else contextlib.nullcontext(),
        ):
            if isinstance(on, SpawnsFor):
                call = (fn, args, name, done, target, derive_lg, task_id)
                spawned.task = on._spawn_for(spawner, *call)
            else:
                spawned.task = on.spawn(
                    fn, *args, name=name, done=done, target=target, derive_lg=derive_lg
                )
        return spawned.task

    def _take_slot(self, task: Task, go: Callable[[], None]) -> None:
        """The pool's gate: *task* runs now if a slot is free, else once one is."""
        with self._lock:
            now = self._free > 0
            if now:
                self._free -= 1
            else:
                self._compact()
                self._pending.append((task, go))
        if now:
            self._run(task, go)

    def _compact(self) -> None:
        """Under the lock: drop the pending tasks that have ended, as a cancel
        ends them, once there are enough; amortized O(1) per append."""
        if len(self._pending) < self._compact_at:
            return
        self._pending = collections.deque(e for e in self._pending if e[0].alive())
        self._compact_at = max(_COMPACT_MIN, 2 * len(self._pending))

    def _run(self, task: Task, go: Callable[[], None]) -> None:
        """Launch *task*, which holds a slot. Not at its end: a lost task
        keeps its slot while its function runs."""
        task._when_returned(self._give_back)
        go()

    def _give_back(self) -> None:
        """A task's slot is free: launch the next pending task, or keep it.
        Never waits or raises; one thread passes the slots on, so a pending
        task that ends as it is launched does not recurse here."""
        with self._lock:
            self._returned += 1
            if self._passing:
                return
            self._passing = True
        while True:
            with self._lock:
                if not self._returned:
                    self._passing = False
                    return
                self._returned -= 1
                if not self._pending:
                    self._free += 1
                    continue
                task, go = self._pending.popleft()
            self._run(task, go)
