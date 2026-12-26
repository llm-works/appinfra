# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Gated: what sits in front of a spawner and holds each task it spawns at a
gate before it is launched, as a Pool and an After do."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from .chan import Chan
from .core.gate import Admit, gated_spawn
from .core.task import H, Spawner, Target, Task, TaskDone, _checked_spawner
from .scope import Scope


class Gated(ABC):
    """A spawner in front of *spawner*: each task spawned through it passes
    its gate, _gate(), before it is launched. The task is the spawner's,
    returned unchanged. It owns nothing: whose a task is, its scope= says."""

    def __init__(self, spawner: Spawner) -> None:
        """A gate in front of *spawner*; TypeError for a Scope."""
        self._spawner = _checked_spawner(spawner)

    @abstractmethod
    def _gate(self, task: Task, go: Callable[[], None]) -> None:
        """Let *task* run: call *go* at once or later, from any thread; never
        wait, never raise."""

    def _admission(self) -> Admit | None:
        """What may refuse a spawn through this one; None if nothing does."""
        return None

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[H] | None = None,
    ) -> H:
        """Spawn *fn*(*args*) on the spawner, as its spawn() does; the task
        runs once it passes the gate.

        Raises:
            RuntimeError: As the spawner's spawn(); and for a spawner that
                spawned the task on another thread, which no gate holds.
            PoolFullError: From a Pool that is full; a RuntimeError.
        """
        return gated_spawn(
            self._gate,
            lambda: self._spawner.spawn(
                fn,
                *args,
                name=name,
                done=done,
                target=target,
                derive_lg=derive_lg,
                scope=scope,
            ),
            admit=self._admission(),
        )
