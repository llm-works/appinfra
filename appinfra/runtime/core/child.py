# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime a process task's child spawns on, made on its first spawn."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ...log import Logger
from .. import fork
from ..chan import Chan
from ..config import Config
from ..errors import NotRunningError
from ..io import IO
from ..stop import StopSignal
from .base import _Runtime
from .ids import TaskIds
from .task import Spawner, Target, Task, TaskDone


class _InChildRuntime(_Runtime):
    """A process task's child's runtime: running as made; starts no process."""

    def __init__(
        self, lg: Logger, config: Config, io: IO, ids: TaskIds, stop: StopSignal
    ) -> None:
        super().__init__(lg, config)
        # The process task's stop is its runtime's: a task spawned once it is
        # set starts stopped, and those running are cancelled then
        # (cancel_tasks()); no task here outlives it
        self._root = stop
        self._io = io
        self._ids = ids
        self._started_runtime = True
        self.own_id: int | None = None  # the next spawn's id, set by spawn_own()

    def _reserved_id(self, fn: Callable[..., Any], target: Target) -> int:
        """The new task's id, from the root's ranges; refuses one not LOCAL."""
        super()._reserved_id(fn, target)
        if target is not Target.LOCAL:
            raise RuntimeError(
                f"only the root runtime spawns a task {target.name}: a process "
                "task's child runs LOCAL ones"
            )
        own, self.own_id = self.own_id, None
        return self._ids.take() if own is None else own

    def cancel_tasks(self) -> None:
        """Cancel every task running here: the process task was stopped."""
        with self._lock:
            running = list(self._tasks.values())
        for t in running:
            t.cancel()


class _ChildRuntime:
    """What a process task's child spawns on: a runtime of the child's own,
    made with the root's *config* on the first spawn. Pickled as the config."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()  # guards everything below
        self._parts: tuple[Logger, IO, StopSignal] | None = None  # set by open()
        self._runtime: _InChildRuntime | None = None  # made by the first spawn
        self._stopped = False

    def __reduce__(self) -> tuple[type[_ChildRuntime], tuple[Config]]:
        """Pickled as its config alone."""
        return (_ChildRuntime, (self._config,))

    def open(self, lg: Logger, io: IO, stop: StopSignal) -> None:
        """In the child, before its call: set its logger, rt-io and stop."""
        self._parts = (lg, io, stop)
        fork.began(self)  # before the first spawn makes a runtime: rt-io runs

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> Task:
        """Runtime.spawn() on the child's runtime, made on the first."""
        return self._running().spawn(
            fn,
            *args,
            name=name,
            done=done,
            target=target,
            derive_lg=derive_lg,
        )

    def _spawn_for(self, spawner: Spawner, *call: Any) -> Task:
        """_Runtime._spawn_for() on the child's runtime."""
        return self._running()._spawn_for(spawner, *call)

    def spawn_own(
        self,
        task_id: int,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None,
        derive_lg: str | None,
    ) -> Task:
        """spawn() the child's own call as a task that keeps *task_id*; called
        before the call spawns anything else."""
        runtime = self._running()
        runtime.own_id = task_id
        return runtime.spawn(fn, *args, name=name, derive_lg=derive_lg)

    def cancel_tasks(self) -> None:
        """Cancel every task spawned in the child; the process task was stopped."""
        with self._lock:
            runtime = self._runtime
        if runtime is not None:
            runtime.cancel_tasks()

    def _running(self) -> _InChildRuntime:
        """The child's runtime, made on the first call; RuntimeError once stopped."""
        with self._lock:
            if self._stopped:
                raise NotRunningError("runtime is not running")
            if self._runtime is None:
                assert self._parts is not None  # open() comes before the call
                lg, io, stop = self._parts
                ids = TaskIds(self._config.process.task_ids)
                self._runtime = _InChildRuntime(lg, self._config, io, ids, stop)
            return self._runtime

    def stop(self) -> None:
        """At the end of the child's call: shut its runtime down, if one was made."""
        with self._lock:
            self._stopped = True
            runtime = self._runtime
        if runtime is not None:
            runtime.shutdown()
