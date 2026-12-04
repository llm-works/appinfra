# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns, holding one of its *limit*
slots for each running task spawned through it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol

from .chan import Chan
from .core.task import Task, TaskDone


class _Spawns(Protocol):
    """What a Pool is put in front of: a Runtime, this_task() or a Scheduler."""

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
    ) -> Task:
        """Call *fn*(*args*) as a task."""
        ...


class Pool:
    """At most *limit* of the tasks spawned through it run at once: spawn()
    waits while that many do, aspawn() awaits, try_spawn() refuses instead.
    Each has the *spawner* spawn the task and returns that Task unchanged.
    A task holds its slot until it has ended, however it ends.

    Example:
        pool = Pool(this_task(), limit=8)
        tasks = [pool.spawn(fetch, url) for url in urls]
        pages = [task.wait() for task in tasks]
    """

    def __init__(self, spawner: _Spawns, limit: int) -> None:
        """A pool of *limit* slots in front of *spawner*."""
        if limit < 1:
            raise ValueError(f"limit must be 1 or more, not {limit}")
        self._spawner = spawner
        # One value for each free slot: a receive takes a slot, and waits
        # while none is free; a send gives one back. Taken by receiving, a
        # slot handed to a caller that left its wait (a cancel, an interrupt)
        # goes back by itself: a channel returns such a value, while a value
        # sent stays delivered
        self._slots: Chan[None] = Chan(limit, process=False)
        for _ in range(limit):
            self._slots.send(None, timeout=0)

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
    ) -> Task:
        """Spawn *fn*(*args*) on the spawner, waiting while *limit* tasks run.

        Raises:
            RuntimeError: On an event loop's thread, which the wait would
                block: aspawn() and try_spawn() are for there.
            StoppedError: If the calling task is told to stop while waiting.
        """
        if asyncio._get_running_loop() is not None:  # as Chan checks it
            raise RuntimeError(
                "spawn() may block the event loop; await aspawn(), or use try_spawn()"
            )
        self._slots.recv()
        return self._spawn(fn, args, name, done, process)

    async def aspawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
    ) -> Task:
        """spawn() for a coroutine, on any event loop; cancelled, it takes no slot.

        Raises:
            StoppedError: If the calling task is told to stop while waiting.
        """
        await self._slots.arecv()
        return self._spawn(fn, args, name, done, process)

    def try_spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
    ) -> Task | None:
        """spawn(), unless *limit* tasks run: then None, at once. It never waits."""
        try:
            self._slots.recv(timeout=0)
        except TimeoutError:
            return None
        return self._spawn(fn, args, name, done, process)

    def _spawn(
        self,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        process: bool,
    ) -> Task:
        """Spawn the task a slot was taken for; the slot goes back as it ends."""
        try:
            task = self._spawner.spawn(fn, *args, name=name, done=done, process=process)
        except BaseException:
            self._free()
            raise
        task._when_ended(self._free)
        return task

    def _free(self) -> None:
        """Give a slot back; neither waits nor raises."""
        self._slots.send(None, timeout=0)
