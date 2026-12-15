# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Gated: what sits in front of a spawner and holds each task it spawns at a
gate before it is launched, as a Pool and an After do."""

from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from .chan import Chan
from .core.gate import gated_spawn, ungated
from .core.task import Spawner, SpawnsFor, Target, Task, TaskContext, TaskDone


class Gated(ABC):
    """A spawner in front of *spawner*: each task spawned through it passes
    its gate, _gate(), before it is launched. The task is the spawner's,
    returned unchanged. A Scope on it reaches through it to the spawner, and
    holds what its tasks spawn through this_task()."""

    def __init__(self, spawner: Spawner) -> None:
        """A gate in front of *spawner*."""
        self._spawner = spawner

    @abstractmethod
    def _gate(self, task: Task, go: Callable[[], None]) -> None:
        """Let *task* run: call *go* at once or later, from any thread; never
        wait, never raise."""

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
        runs once it passes the gate.

        Raises:
            RuntimeError: As the spawner's spawn(); and for a spawner that
                spawned the task on another thread, which no gate holds.
        """
        return gated_spawn(
            self._gate,
            lambda: self._spawner.spawn(
                fn, *args, name=name, done=done, target=target, derive_lg=derive_lg
            ),
        )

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
        Scope on this. The rest: as SpawnsFor._spawn_for()."""
        on, from_task = self._spawner, False
        if isinstance(on, TaskContext) and on._spawner is not None:
            on, from_task = on._spawner, True
        call = (fn, args, name, done, target, derive_lg, task_id)

        def spawn() -> Task:
            # Through this_task(), no gate of a Gated under the scope on it
            with ungated() if from_task else contextlib.nullcontext():
                if isinstance(on, SpawnsFor):
                    return on._spawn_for(spawner, *call)
                return on.spawn(
                    fn, *args, name=name, done=done, target=target, derive_lg=derive_lg
                )

        return gated_spawn(self._gate, spawn)  # this one's gate
