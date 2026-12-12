# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Gates: what a task spawned through a Pool or a Group passes before it is
launched. The runtime registers the task first, so spawn() never waits."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # A cycle: a task's this_task().spawn() is ungated()
    from .task import Task


class Gate(Protocol):
    """Lets a registered task run: calls *go* once it may, at once or later,
    from any thread. Never waits, and never raises."""

    def __call__(self, task: Task, go: Callable[[], None]) -> None: ...


class _Gates:
    """The gates of one spawn, outermost first; the first registration takes
    them. Once open, a gate reached later adds nothing."""

    __slots__ = ("gates", "open", "taken")

    def __init__(self, gates: list[Gate], *, open: bool = False) -> None:
        self.gates = gates
        self.open = open
        self.taken = False


# In a spawn through a Pool or a Group: the gates its task is to pass
_gates: contextvars.ContextVar[_Gates | None] = contextvars.ContextVar(
    "appinfra_runtime_gates", default=None
)


class Spawned:
    """What the block of gated() spawned: the block sets *task* to the Task
    the spawner returned."""

    __slots__ = ("task",)

    task: Task


@contextlib.contextmanager
def gated(gate: Gate) -> Iterator[Spawned]:
    """The task the block spawns passes *gate*: after those of the spawn the
    block is in, if any.

    Raises:
        RuntimeError: The block spawned no task in its own context, as a
            spawner that spawns on another thread does: the task passed no
            gate, and is cancelled.
    """
    spawned = Spawned()
    held = _gates.get()
    if held is not None and not held.taken:
        if not held.open:
            held.gates.append(gate)
        yield spawned  # the outer gated() checks the spawn
        return
    gates = _Gates([gate])
    token = _gates.set(gates)
    try:
        yield spawned
    finally:
        _gates.reset(token)
    if not gates.taken:
        # Launched already, by the spawner's other thread: no gate holds it,
        # and the caller gets no handle to it
        task: Task | None = getattr(spawned, "task", None)
        if task is not None:
            task.cancel()
        raise RuntimeError(
            "the spawner launched the task outside its spawn() call: "
            "a Pool or a Group cannot bound it, and it is cancelled"
        )


@contextlib.contextmanager
def ungated() -> Iterator[None]:
    """The task the block spawns passes no gate reached inside it: those of
    the spawn the block is in, if any, only."""
    held = _gates.get()
    if held is not None and not held.taken:
        was, held.open = held.open, True
        try:
            yield
        finally:
            held.open = was
        return
    token = _gates.set(_Gates([], open=True))
    try:
        yield
    finally:
        _gates.reset(token)


def take_gates() -> list[Gate]:
    """The gates of the spawn under way, once: what it spawns along the way,
    and what the task spawns, passes none of them."""
    held = _gates.get()
    if held is None or held.taken:
        return []
    held.taken = True
    return held.gates


def run_gates(gates: list[Gate], task: Task, launch: Callable[[], object]) -> None:
    """Have *task* pass *gates* in turn, then call *launch*."""
    if not gates:
        launch()
        return
    rest = gates[1:]
    gates[0](task, lambda: run_gates(rest, task, launch))
