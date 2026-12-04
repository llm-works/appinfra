# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a process task's child spawns on: a runtime of the child's own, made
on its first spawn, its tasks' ids taken from the root's ranges."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..chan import Chan
from ..config import Config
from ..io import IO
from ..stop import StopToken
from .base import _Runtime
from .ids import TaskIds
from .task import Task, TaskDone


class _InChildRuntime(_Runtime):
    """A process task's child's runtime, running: on the child's rt-io, which
    the child stops, its tasks' ids from the root's ranges. Its stop is the
    child's, at the end of the call: nothing at exit. It starts no process."""

    def __init__(self, lg: Logger, config: Config, io: IO, ids: TaskIds) -> None:
        super().__init__(lg, config)
        self._io = io
        self._ids = ids
        self._started_runtime = True

    def _reserved_id(self, fn: Callable[..., Any], process: bool) -> int:
        """Refuse a process task; the new task's id, taken before spawn()
        holds the lock, as taking a range waits for the root.

        Raises:
            TypeError: If *fn* is an async generator function, or if
                *process* is asked for an async function.
            RuntimeError: If *process* is asked at all.
        """
        super()._reserved_id(fn, process)
        if process:
            raise RuntimeError(
                "only the root runtime starts processes: a process task's child "
                "runs thread and async tasks"
            )
        return self._ids.take()


class _ChildRuntime:
    """What a process task's child spawns on: a runtime of the child's own,
    made with the root's *config* on the first spawn, on the child's rt-io,
    its tasks' ids from the root's ranges. Made once by each runtime, pickled
    to every child with the config alone: the rest is the child's."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()  # guards everything below
        self._parts: tuple[Logger, IO] | None = None  # set by open()
        self._runtime: _InChildRuntime | None = None  # made by the first spawn
        self._stopped = False

    def __reduce__(self) -> tuple[type[_ChildRuntime], tuple[Config]]:
        """Pickled as its config: the lock, the logger and rt-io are the
        child's."""
        return (_ChildRuntime, (self._config,))

    def open(self, lg: Logger, io: IO) -> None:
        """In the child, before its call: the runtime's logger as carried
        over, and the child's rt-io."""
        self._parts = (lg, io)

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        token: StopToken | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Runtime.spawn() on the child's runtime, made on the first."""
        return self._running().spawn(
            fn,
            *args,
            name=name,
            token=token,
            done=done,
            process=process,
            derive_lg=derive_lg,
        )

    def _running(self) -> _InChildRuntime:
        """The child's runtime, made now if this is the first spawn.

        Raises:
            RuntimeError: Once the child's call has ended (stop()).
        """
        with self._lock:
            if self._stopped:
                raise RuntimeError("runtime is not running")
            if self._runtime is None:
                assert self._parts is not None  # open() comes before the call
                lg, io = self._parts
                ids = TaskIds(self._config.process.task_ids)
                self._runtime = _InChildRuntime(lg, self._config, io, ids)
            return self._runtime

    def stop(self) -> None:
        """At the end of the child's call: shut its runtime down, if one was
        made, which waits for its tasks, the config's stop_timeout at most,
        and hard-stops those still running. One that did not end is logged:
        the child exits, which ends it."""
        with self._lock:
            self._stopped = True
            runtime = self._runtime
        if runtime is not None:
            runtime._shutdown_logging()
