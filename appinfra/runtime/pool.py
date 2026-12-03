# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns. It runs nothing itself:
it holds *limit* slots, takes one for each task it has its spawner spawn,
and gets it back when the runtime sees that task end."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol

from .chan import Chan
from .core.task import Task, TaskDone


class _Spawns(Protocol):
    """What a Pool is put in front of: a Runtime, this_task() or a Scheduler,
    by the part of spawn() the three share."""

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
    Each has the *spawner* spawn the task and returns that Task unchanged:
    its wait, its cancel and its end are the spawner's, as is its stop. The
    pool has none of its own, and nothing to close.

    A task holds its slot until it has ended, however it ends: the slot comes
    back as the runtime sees the end, not through code in the task, so a
    process that was killed frees its slot as well. It is back by the time
    join(), wait() or alive() report the end; a spawn that takes it may still
    see the task alive for a moment.

    Example:
        pool = Pool(this_task(), limit=8)
        tasks = [pool.spawn(fetch, url) for url in urls]
        pages = [task.wait() for task in tasks]
    """

    def __init__(self, spawner: _Spawns, limit: int) -> None:
        """A pool of *limit* slots in front of *spawner*.

        Raises:
            ValueError: If *limit* is below 1.
        """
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
        """Spawn *fn*(*args*) on the spawner, as its spawn() does; while
        *limit* tasks run, wait for one to end first.

        Raises:
            RuntimeError: On an event loop's thread, which the wait would
                block: aspawn() and try_spawn() are for there.
            StoppedError: If the calling task is told to stop while waiting.
            BaseException: Whatever the spawner's spawn() raises.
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
        """spawn(), on any event loop, which runs while this waits for a
        slot. Cancelled, it takes none.

        Raises:
            StoppedError: If the calling task is told to stop while waiting.
            BaseException: Whatever the spawner's spawn() raises.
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
        """spawn(), unless *limit* tasks run. It never waits: for any thread,
        an event loop's included.

        Returns:
            None, at once, if *limit* tasks run.

        Raises:
            BaseException: Whatever the spawner's spawn() raises.
        """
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
        """Have the spawner spawn the task a slot was taken for. The slot
        goes back as that task ends; now, if there is no task."""
        try:
            task = self._spawner.spawn(fn, *args, name=name, done=done, process=process)
        except BaseException:
            self._free()
            raise
        task._when_ended(self._free)
        return task

    def _free(self) -> None:
        """Give a slot back; on whichever thread the task ended on. It
        neither waits nor raises: the channel has room for the slot it gives
        back, which was taken from it."""
        self._slots.send(None, timeout=0)
