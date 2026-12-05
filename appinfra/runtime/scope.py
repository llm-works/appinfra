# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks that end with their owner, stopped and waited for at close."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from collections.abc import Awaitable, Callable, Coroutine
from types import TracebackType
from typing import Any, TypeVar

from .chan import Chan, ClosedError
from .core.task import Spawner, Task, TaskDone, _Running, _running
from .deadline import _deadline, _left

T = TypeVar("T")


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

    def __init__(
        self, spawner: Spawner, *, name: str | None = None, timeout: float | None = None
    ) -> None:
        """A scope on *spawner* (a Runtime, this_task() or a Scheduler); *name*
        is the default name of its tasks. Leaving the ``with`` block waits up to
        *timeout* seconds, for ever if None, then kills what is left."""
        self._spawner = spawner
        self._name = name
        self._timeout = timeout
        self._lock = threading.Lock()  # never held across a spawn or a wait
        self._closed = False
        self._spawning = 0  # spawns under way, their tasks not added yet
        # Closed once the scope is closed and no spawn is under way: a close
        # waits on it, so it sees every task
        self._settled: Chan[None] = Chan(0, process=False)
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
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Spawn *fn*(*args*) in the scope, as the spawner's spawn() does.

        Raises:
            RuntimeError: Once the scope is closing.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("the scope is closed: it takes no more tasks")
            self._spawning += 1
        try:
            task = self._spawner.spawn(
                fn,
                *args,
                name=name or self._name,
                done=done,
                process=process,
                derive_lg=derive_lg,
            )
        except BaseException:
            self._spawned(None)
            raise
        self._spawned(task)
        # Dropped once marked ended, not as it ends: a close in between still
        # joins it. At once, if it has ended already
        task._once_ended(functools.partial(self._ended, task))
        return task

    def close(self, timeout: float | None = None) -> bool:
        """Stop every task still running and wait up to *timeout* seconds for
        each to end; True once all have. Waits as Task.join() does, so the
        caller's own stop does not cut it short. A later spawn() is refused;
        one under way is waited for, within *timeout*.

        Raises:
            RuntimeError: Once every task is cancelled: from one of the
                scope's own tasks, which cannot wait for itself; on an event
                loop's thread while a task runs or a spawn is under way, where
                aclose() is for.
        """
        deadline, settled = self._close(timeout)
        # Before the spawns under way: one may wait for the caller's own end
        _refuse_own_wait(self.tasks, _running())
        self._refuse_a_loop(timeout, settled)
        if not settled:
            # In an empty context, off the caller's token, which may have
            # stopped: as join() waits
            run = contextvars.Context().run
            wait = functools.partial(run, self._settled.recv, _left(deadline))
            settled = _settled_by(wait)
        tasks = self._cancelled()  # also those a spawn under way added
        return all(task.join(_left(deadline)) for task in tasks) and settled

    async def aclose(self, timeout: float | None = None) -> bool:
        """close(), on any event loop, which runs meanwhile. A cancel of the
        caller, its stop, waits on and is raised after; a second, its kill,
        kills the tasks left and is raised at once. Cancels the caller had
        before the call count, as one that leaves an async with.

        Raises:
            RuntimeError: From one of the scope's own tasks, once every task
                is cancelled: it cannot wait for itself.
        """
        return await self._past_a_stop(self._aclosed(timeout, _running()))

    async def _aclosed(self, timeout: float | None, caller: _Running | None) -> bool:
        """aclose()'s close; run off the caller's token and cancel, so the
        *caller*, read before, is passed in."""
        deadline, settled = self._close(timeout)
        # Before the spawns under way, as close(); after, for a caller whose
        # own spawn was one of them
        _refuse_own_wait(self.tasks, caller)
        if not settled:
            settled = await _asettled_by(self._settled.arecv(_left(deadline)))
        tasks = self._cancelled()  # every task by now, a caller spawned late too
        _refuse_own_wait(tasks, caller)
        return all([await task.ajoin(_left(deadline)) for task in tasks]) and settled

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
        await self._past_a_stop(self._aexited(_running()))

    async def _aexited(self, caller: _Running | None) -> None:
        """__aexit__'s close, then its kill of what outlived the timeout."""
        if not await self._aclosed(self._timeout, caller):
            self._kill_the_rest()

    async def _past_a_stop(self, work: Coroutine[Any, Any, T]) -> T:
        """Await *work* to its end through a first cancel of the caller, its
        stop, then raise that; a second, its kill, kills the tasks left, ends
        *work* and is raised. *work* runs off the caller's token."""
        # The cancels asked of the caller count, not those caught here: one may
        # have come before (it left an async with), and a kill asks two
        if _cancels() >= 2:  # killed before the close began: no wait at all
            work.close()
            self._close(0)  # spawns refused, every task cancelled
            self._kill_the_rest()
            raise asyncio.CancelledError
        running = asyncio.get_running_loop().create_task(
            work, context=contextvars.Context()
        )
        try:
            return await asyncio.shield(running)
        except asyncio.CancelledError:
            if running.done():  # ended as the cancel came: nothing left to wait for
                error = None if running.cancelled() else running.exception()
                if error is not None:  # its own failure, over the cancel
                    raise error from None
                raise
            if _cancels() < 2 and await _outlasted(running):
                raise
            self._kill_the_rest()
            running.cancel()
            raise

    def _kill_the_rest(self) -> None:
        """Kill each task still running past the close; drop those lost, as a
        thread is, which stay alive until they return by themselves."""
        for task in self.tasks:
            if task.kill().lost:
                self._ended(task)

    def _close(self, timeout: float | None) -> tuple[float | None, bool]:
        """Refuse spawns from now on, and cancel every task: first, as a spawn
        under way may wait for one to end. Returns the deadline *timeout* gives,
        and whether no spawn is under way."""
        with self._lock:
            self._closed = True
            settled = self._spawning == 0
        if settled:
            self._settled.close()
        self._cancelled()
        return _deadline(timeout), settled

    def _refuse_a_loop(self, timeout: float | None, settled: bool) -> None:
        """Raise RuntimeError on an event loop's thread, as Chan does, if the
        close has anything left to wait for; the tasks are cancelled by then."""
        waits = not settled or bool(self.tasks)
        if waits and timeout != 0 and asyncio._get_running_loop() is not None:
            raise RuntimeError(
                "close() may block the event loop; await aclose(), or pass timeout=0"
            )

    def _cancelled(self) -> tuple[Task, ...]:
        """Cancel every task still running; returns them."""
        tasks = self.tasks
        for task in tasks:
            task.cancel()
        return tasks

    def _spawned(self, task: Task | None) -> None:
        """A spawn is over, with *task* or none: add it; cancel it if the scope
        closed meanwhile, and settle the close if it was the last one."""
        with self._lock:
            if task is not None:
                self._live[task.id] = task
            self._spawning -= 1
            closing = self._closed
            settled = closing and self._spawning == 0
        if closing and task is not None:
            task.cancel()  # a close past its timeout no longer cancels it
        if settled:
            self._settled.close()

    def _ended(self, task: Task) -> None:
        """A task's end hook: drop it; neither blocks nor raises."""
        with self._lock:
            self._live.pop(task.id, None)


def _refuse_own_wait(tasks: tuple[Task, ...], caller: _Running | None) -> None:
    """RuntimeError if the *caller* is one of *tasks*, as join() refuses a
    task waiting for itself: the close runs where no task is current, so
    join()'s own check cannot see it."""
    own = None if caller is None else caller.task()
    for task in tasks:
        if task._t is own:
            raise RuntimeError(f"task {task.id} cannot wait for itself")


def _cancels() -> int:
    """The cancels asked of the current asyncio task and not withdrawn."""
    task = asyncio.current_task()
    return 0 if task is None else task.cancelling()


async def _outlasted(running: asyncio.Task[Any]) -> bool:
    """Wait for *running* through the caller's stop: True once it ended,
    False at a further cancel, the caller's kill."""
    try:
        await asyncio.shield(running)
    except asyncio.CancelledError:
        return False
    return True


def _settled_by(wait: Callable[[], Any]) -> bool:
    """True once the spawns under way are over (the Chan closed), False if
    *wait* timed out first."""
    try:
        wait()
    except ClosedError:
        return True
    except TimeoutError:
        return False
    raise AssertionError("nothing is ever sent on the settled Chan")


async def _asettled_by(waiting: Awaitable[Any]) -> bool:
    """_settled_by(), awaiting *waiting*."""
    try:
        await waiting
    except ClosedError:
        return True
    except TimeoutError:
        return False
    raise AssertionError("nothing is ever sent on the settled Chan")
