# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks that end with their owner, stopped and waited for at close."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import threading
from collections.abc import Callable, Coroutine
from types import TracebackType
from typing import Any, cast

from .chan import Chan
from .core.loop import was_killed
from .core.task import (
    Spawner,
    Target,
    Task,
    TaskContext,
    TaskDone,
    _running,
    _TokenSpawner,
)
from .deadline import _deadline, _left
from .pool import Pool
from .stop import StopToken


def _check_takes_token(spawner: Spawner) -> None:
    """Raise TypeError unless *spawner*'s spawn() takes a token."""
    params = inspect.signature(spawner.spawn).parameters
    token = params.get("token")
    by_keyword = (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )
    taken = token is not None and token.kind in by_keyword
    if not taken and all(p.kind is not p.VAR_KEYWORD for p in params.values()):
        raise TypeError(
            f"{type(spawner).__name__}.spawn() takes no token: token= needs a "
            "Runtime, this_task() or a Scheduler"
        )


class Scope:
    """Tasks that do not outlive their owner: close(), or leaving its ``with``
    block, stops every task still running and waits for each to end.

    A task's failure stays with it: the others run on, and the scope keeps no
    outcome. It keeps a task only while it runs, so it suits work that keeps
    coming, such as a task per connection. Each task is the spawner's own. On
    this_task(), or with a token, it derives from that owner's token, whichever
    task spawns it: a stop of the owner stops them, and close() still waits.
    Without either there is no owner, and only close() stops them together.

    Example:
        with Scope(this_task()) as scope:
            for conn in listener:
                scope.spawn(serve, conn)
    """

    def __init__(
        self,
        spawner: Spawner,
        *,
        name: str | None = None,
        timeout: float | None = None,
        token: StopToken | None = None,
    ) -> None:
        """A scope on *spawner* (a Runtime, this_task() or a Scheduler); *name*
        is the default name of its tasks. Leaving the ``with`` block waits up to
        *timeout* seconds, for ever if None, then kills what is left.

        Args:
            token: The owner's token, which the tasks derive from, if not that
                of the task given as this_task().

        Raises:
            TypeError: For a Pool, whose spawn() waits: it goes in front,
                Pool(scope, limit), or spawns onto the scope with on=. For a
                *token* with a spawner whose spawn() takes none.
        """
        if isinstance(spawner, Pool):
            raise TypeError(
                "a Pool waits inside spawn(): put it in front, Pool(scope, limit), "
                "or pass on=scope to its spawn()"
            )
        if token is not None:
            _check_takes_token(spawner)
        elif isinstance(spawner, TaskContext):
            token = spawner.token
        # The owner's token is passed by the scope: without one a spawner's
        # tasks derive from the runtime's, and stop with no task
        self._spawn: Callable[..., Task] = (
            spawner.spawn
            if token is None
            else functools.partial(cast(_TokenSpawner, spawner).spawn, token=token)
        )
        self._name = name
        self._timeout = timeout
        # Held across a spawn, and taken as a close begins: no spawn straddles
        # a close, so the close sees every task. The spawner must not wait
        self._gate = threading.Lock()
        self._closed = False  # under the gate
        self._lock = threading.Lock()  # an end hook takes it: never across a spawn
        self._live: dict[int, Task] = {}  # by id, in spawn order, until each ends

    @property
    def tasks(self) -> tuple[Task, ...]:
        """The tasks still running, in spawn order."""
        with self._lock:
            # One marked ended is dropped by its wake just after: not running
            return tuple(task for task in self._live.values() if task.alive())

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target = Target.LOCAL,
        derive_lg: str | None = None,
    ) -> Task:
        """Spawn *fn*(*args*) in the scope, as the spawner's spawn() does.

        Raises:
            RuntimeError: Once the scope is closing.
        """
        with self._gate:
            if self._closed:
                raise RuntimeError("the scope is closed: it takes no more tasks")
            task = self._spawn(
                fn,
                *args,
                name=name or self._name,
                done=done,
                target=target,
                derive_lg=derive_lg,
            )
            with self._lock:
                self._live[task.id] = task
        # Dropped once marked ended, not as it ends: a close in between still
        # joins it. At once, if it has ended already
        task._once_ended(functools.partial(self._ended, task))
        return task

    def close(self, timeout: float | None = None) -> bool:
        """Stop every task still running and wait up to *timeout* seconds for
        each to end; True once all have. Waits as Task.join() does, so the
        caller's own stop does not cut it short. A later spawn() is refused.

        Raises:
            RuntimeError: Once every task is cancelled: from one of the
                scope's own tasks, which cannot wait for itself; on an event
                loop's thread while a task runs, where aclose() is for.
        """
        deadline = _deadline(timeout)
        tasks = self._close()
        if tasks and timeout != 0 and asyncio._get_running_loop() is not None:
            raise RuntimeError(
                "close() may block the event loop; await aclose(), or pass timeout=0"
            )
        return all(task.join(_left(deadline)) for task in tasks)

    async def aclose(self, timeout: float | None = None) -> bool:
        """close(), on any event loop, which runs meanwhile. A cancel of the
        caller, its stop, does not cut the wait short: it is raised once the
        tasks have ended. A runtime task's kill ends the wait, kills the
        tasks left and is raised at once.

        Raises:
            RuntimeError: From one of the scope's own tasks, once every task
                is cancelled: it cannot wait for itself.
        """
        return await self._aclosed(timeout, kill_left=False)

    def __enter__(self) -> Scope:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self.close(self._timeout):
            self._kill_the_rest()

    async def __aenter__(self) -> Scope:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._aclosed(self._timeout, kill_left=True)

    def _close(self) -> tuple[Task, ...]:
        """Refuse spawns from now on and cancel every task; returns them.
        RuntimeError from one of them: it cannot wait for itself."""
        with self._gate:  # a spawn under way has added its task by now
            self._closed = True
        tasks = self.tasks
        for task in tasks:
            task.cancel()
        running = _running()
        own = None if running is None else running.task()
        for task in tasks:
            if task._t is own:
                raise RuntimeError(f"task {task.id} cannot wait for itself")
        return tasks

    async def _aclosed(self, timeout: float | None, *, kill_left: bool) -> bool:
        """aclose(); with *kill_left*, kill what outlived *timeout*."""
        deadline = _deadline(timeout)
        tasks = self._close()
        if was_killed():  # before the close began: no wait at all
            self._kill_the_rest()
            raise asyncio.CancelledError
        return await self._through_stops(self._joined(tasks, deadline, kill_left))

    async def _joined(
        self, tasks: tuple[Task, ...], deadline: float | None, kill_left: bool
    ) -> bool:
        """True once each of *tasks* has ended, False at *deadline*."""
        ended = all([await task.ajoin(_left(deadline)) for task in tasks])
        if kill_left and not ended:
            self._kill_the_rest()
        return ended

    async def _through_stops(self, joins: Coroutine[Any, Any, bool]) -> bool:
        """Await *joins* to its end through every cancel of the caller, then
        raise the last one, as asyncio.TaskGroup waits. A runtime task's kill
        kills the tasks left and is raised at once. *joins* runs off the
        caller's token."""
        running = asyncio.get_running_loop().create_task(
            joins, context=contextvars.Context()
        )
        stop: asyncio.CancelledError | None = None
        while True:
            try:
                ended = await asyncio.shield(running)
                break
            except asyncio.CancelledError as cancel:
                if running.cancelled():  # not the caller's: the loop is ending
                    raise
                if was_killed():
                    self._kill_the_rest()
                    running.cancel()
                    raise
                stop = cancel  # a stop: the tasks are cancelled already; wait on
        if stop is not None:
            raise stop
        return ended

    def _kill_the_rest(self) -> None:
        """Kill each task still running past the close; one lost by it, as a
        thread is, has ended, and is dropped as any ended task. An interrupt
        one's end function raises is raised once all are killed."""
        interrupt: BaseException | None = None
        for task in self.tasks:
            try:
                task.kill()
            except BaseException as e:
                interrupt = interrupt or e
        if interrupt is not None:
            try:
                raise interrupt
            finally:
                del interrupt  # its traceback holds this frame

    def _ended(self, task: Task) -> None:
        """A task's end hook: drop it; neither blocks nor raises."""
        with self._lock:
            self._live.pop(task.id, None)
