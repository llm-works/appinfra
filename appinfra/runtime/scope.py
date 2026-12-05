# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks that end with their owner, stopped and waited for at close."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any

from .chan import Chan
from .core.task import Spawner, Task, TaskDone


class Scope:
    """Tasks that do not outlive their owner: close(), or leaving its ``with``
    block, stops every task still running and waits for each to end.

    A task's failure stays with it: the others run on, and the scope keeps no
    outcome. It keeps a task only while it runs, so it suits work that keeps
    coming, such as a task per connection. Each task is the spawner's own: on
    this_task(), a stop of the owner stops them, and close() still waits.

    Example:
        with Scope(this_task()) as scope:
            for conn in listener:
                scope.spawn(serve, conn)
    """

    def __init__(self, spawner: Spawner, *, name: str | None = None) -> None:
        """A scope on *spawner* (a Runtime, this_task() or a Scheduler); *name*
        is the default name of its tasks."""
        self._spawner = spawner
        self._name = name
        # Held across a spawn, and taken as a close begins: no spawn straddles
        # it, so the close sees every task. Apart from the lock an end hook
        # takes, which must never wait on a spawn
        self._gate = threading.Lock()
        self._closed = False  # under the gate
        self._lock = threading.Lock()
        self._live: dict[int, Task] = {}  # by id, in spawn order, until each ends

    @property
    def tasks(self) -> tuple[Task, ...]:
        """The tasks still running, in spawn order."""
        with self._lock:
            return tuple(self._live.values())

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Spawn *fn*(*args*) in the scope, as the spawner's spawn() does.

        Raises:
            RuntimeError: Once the scope is closing.
        """
        with self._gate:
            if self._closed:
                raise RuntimeError("the scope is closed: it takes no more tasks")
            task = self._spawner.spawn(
                fn,
                *args,
                name=name or self._name,
                done=done,
                process=process,
                derive_lg=derive_lg,
            )
            with self._lock:
                self._live[task.id] = task
        # Dropped as it ends; at once, if it has ended already
        task._when_ended(functools.partial(self._ended, task))
        return task

    def close(self, timeout: float | None = None) -> bool:
        """Stop every task still running and wait up to *timeout* seconds for
        each to end; True once all have. Waits as Task.join() does, so the
        caller's own stop does not cut it short. A later spawn() is refused.

        Raises:
            RuntimeError: On an event loop's thread while a task runs: aclose()
                is for there.
        """
        deadline = self._close(timeout)
        tasks = self.tasks  # all there will be: spawns are refused from now on
        for task in tasks:
            task.cancel()
        return all(task.join(_left(deadline)) for task in tasks)

    async def aclose(self, timeout: float | None = None) -> bool:
        """close(), on any event loop, which runs meanwhile."""
        deadline = self._close(timeout)
        tasks = self.tasks
        for task in tasks:
            task.cancel()
        return all([await task.ajoin(_left(deadline)) for task in tasks])

    def __enter__(self) -> Scope:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> Scope:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _close(self, timeout: float | None) -> float | None:
        """Refuse spawns from now on, once any under way has added its task; the
        deadline *timeout* gives, if any."""
        with self._gate:
            self._closed = True
        return None if timeout is None else time.monotonic() + timeout

    def _ended(self, task: Task) -> None:
        """A task's end hook: drop it; neither blocks nor raises."""
        with self._lock:
            self._live.pop(task.id, None)


def _left(deadline: float | None) -> float | None:
    """Seconds until *deadline*, never below 0; None without one."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
