# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""After: a gate in front of something that spawns, holding each task it
spawns pending until a Promise is settled."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from .chan import Promise
from .core.task import Spawner, Task
from .gated import Gated


class After(Gated):
    """The tasks spawned through it are pending until *promise* is settled:
    made and registered, holding nothing they run on, a Scheduler's worker
    included. spawn() never waits. Once the promise has a value they are
    launched; if it fails, each ends stopped, without its call, as a pending
    task that is cancelled, and the promise keeps the error. The task is the
    spawner's, returned unchanged.

    Example:
        go: Promise[None] = Promise()
        task = After(rt, go).spawn(serve, port)  # pending
        go.settle(None)  # launched
    """

    def __init__(self, spawner: Spawner, promise: Promise[Any]) -> None:
        """A gate on *promise* in front of *spawner*: a Runtime, this_task(),
        a Scheduler, a Scope, a Pool or another After.

        Raises:
            TypeError: If *promise* was made in another process.
        """
        if not promise._homed_here():
            raise TypeError("After needs a Promise made in this process")
        super().__init__(spawner)
        self._promise = promise

    def _gate(self, task: Task, go: Callable[[], None]) -> None:
        """The gate: let *task* go once the promise is settled, on rt-io; at
        once, on this thread, if it is settled already."""
        forget: list[Callable[[], None]] = []
        react = functools.partial(self._open, task, go, forget)
        leave = self._promise._when_settled(task._t.post, react)
        if leave is None:  # settled already
            react()
            return
        # One ended while pending, cancelled say, lets go of the promise
        forget.append(task._once_ended(leave))
        if self._promise.is_settled():  # _open() may have run before the append
            forget[0]()

    def _open(
        self, task: Task, go: Callable[[], None], forget: list[Callable[[], None]]
    ) -> None:
        """The promise is settled: launch *task* if it has a value, else stop
        it. Either way the hook that would leave the promise at its end is
        dropped first: it holds the gate and its wait for as long as the task
        runs."""
        for hook in forget:
            hook()
        try:
            self._promise.wait(0)
        except BaseException:
            task.cancel()
            return
        go()
