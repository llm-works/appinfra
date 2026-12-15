# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""After: a gate in front of something that spawns, holding each task it
spawns pending until a Promise is settled."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from .chan import Chan, Promise
from .chan.proxy import homed_elsewhere
from .chan.waiter import Posted
from .core.gate import gated_spawn
from .core.task import Spawner, Target, Task, TaskDone


class After:
    """The tasks spawned through it are pending until *promise* is settled:
    made and registered, holding nothing they run on, a Scheduler's worker
    included. spawn() never waits. Once the promise has a value they are
    launched; if it fails, each ends stopped, without its call, as a pending
    task that is cancelled. The task is the spawner's, returned unchanged.

    Example:
        go: Promise[None] = Promise()
        task = After(rt, go).spawn(serve, port)  # pending
        go.settle(None)  # launched
    """

    def __init__(self, spawner: Spawner, promise: Promise[Any]) -> None:
        """A gate on *promise* in front of *spawner*: a Runtime, this_task(),
        a Scheduler, a Scope or a Pool.

        Raises:
            TypeError: If *promise* was made in another process.
        """
        if homed_elsewhere(promise._chan):
            raise TypeError("After needs a Promise made in this process")
        self._spawner = spawner
        self._promise = promise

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
        runs once the promise has a value.

        Raises:
            RuntimeError: As the spawner's spawn(); and for a spawner that
                spawned the task on another thread, which no gate holds.
        """
        return gated_spawn(
            self._hold,
            lambda: self._spawner.spawn(
                fn, *args, name=name, done=done, target=target, derive_lg=derive_lg
            ),
        )

    def _hold(self, task: Task, go: Callable[[], None]) -> None:
        """The gate: let *task* go once the promise is settled, on rt-io."""
        waiter = Posted(task._t.post, functools.partial(self._open, task, go))
        if not self._promise._wakes(waiter):  # settled already
            self._open(task, go)
            return
        # One ended while pending, cancelled say, lets go of the promise
        task._once_ended(functools.partial(self._promise._unwakes, waiter))

    def _open(self, task: Task, go: Callable[[], None]) -> None:
        """The promise is settled: launch *task* if it has a value, else stop it."""
        try:
            self._promise.wait(0)
        except BaseException:
            task.cancel()
            return
        go()
