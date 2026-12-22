# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Gates: what a task spawned through a Pool, an After or a Group passes
before it is launched. The runtime registers the task first, so spawn()
never waits."""

from __future__ import annotations

import contextvars
from collections.abc import Callable
from typing import Protocol, TypeVar

from .task import Task

T = TypeVar("T", bound=Task)


class Gate(Protocol):
    """Lets a registered task run: calls *go* once it may, at once or later,
    from any thread. Never waits, and never raises."""

    def __call__(self, task: Task, go: Callable[[], None]) -> None: ...


class _Gates:
    """The gates of one spawn, outermost first; the first registration takes
    them."""

    __slots__ = ("gates", "taken")

    def __init__(self, gates: list[Gate]) -> None:
        self.gates = gates
        self.taken = False


# In a spawn through a Pool, an After or a Group: the gates its task is to pass
_gates: contextvars.ContextVar[_Gates | None] = contextvars.ContextVar(
    "appinfra_runtime_gates", default=None
)


def gated_spawn(gate: Gate, spawn: Callable[[], T]) -> T:
    """The task *spawn* spawns, past *gate*: after those of the spawn this
    is in, if any.

    Raises:
        RuntimeError: *spawn* spawned no task in its own context, as a
            spawner that spawns on another thread does: the task passed no
            gate, and is cancelled.
    """
    held = _gates.get()
    if held is not None and not held.taken:
        held.gates.append(gate)
        return spawn()  # the outer gated_spawn() checks the spawn
    gates = _Gates([gate])
    token = _gates.set(gates)
    try:
        task = spawn()
    finally:
        _gates.reset(token)
    if not gates.taken:
        # Launched already, by the spawner's other thread: no gate holds it,
        # and the caller gets no handle to it
        task.cancel()
        raise RuntimeError(
            "the spawner launched the task outside its spawn() call: "
            "no gate can hold it, and it is cancelled"
        )
    return task


def take_gates() -> list[Gate]:
    """The gates of the spawn under way, once: what it spawns along the way,
    and what the task spawns, passes none of them."""
    held = _gates.get()
    if held is None or held.taken:
        return []
    held.taken = True
    # The task's context, copied at its spawn, keeps *held*: not the gates
    gates, held.gates = held.gates, []
    return gates


def run_gates(gates: list[Gate], task: Task, launch: Callable[[], object]) -> None:
    """Have *task* pass *gates* in turn, then call *launch*."""
    if not gates:
        launch()
        return
    rest = gates[1:]
    gates[0](task, lambda: run_gates(rest, task, launch))
