# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Gates: what a task spawned through a Pool, an After or a Group passes
before it is launched. The runtime registers the task first, so spawn()
never waits. A gate may refuse the task before that, by its Admit."""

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


# Asked as the task of this id is about to be registered, under the runtime's
# lock: what gates that task, in place of the gate it came with. Raises to
# refuse the spawn: nothing of the task is left then
Admit = Callable[[int], Gate]


class Gates:
    """The gates of one spawn, outermost first. The one spawned through, the
    first that may hold the task, alone may refuse it: past one that holds
    it, there may be no spawn() to raise from any more."""

    __slots__ = ("_gates", "_at", "_admit")

    def __init__(
        self, gates: list[Gate], at: int | None = None, admit: Admit | None = None
    ) -> None:
        """*gates*, the one spawned through at *at* if not None, its Admit *admit*."""
        self._gates, self._at, self._admit = gates, at, admit

    def with_gate(self, gate: Gate, admit: Admit | None, holds: bool) -> Gates:
        """These and *gate*, behind them; *admit* and *holds* are gated_spawn()'s."""
        gates = [*self._gates, gate]
        if holds and self._at is None:
            return Gates(gates, len(self._gates), admit)
        return Gates(gates, self._at, self._admit)

    def admit(self, task_id: int) -> None:
        """Have the gate spawned through admit the task *task_id*, or raise."""
        if self._admit is not None and self._at is not None:
            self._gates[self._at] = self._admit(task_id)

    def run(self, task: Task, launch: Callable[[], object]) -> None:
        """Have *task* pass each gate in turn, then call *launch*."""
        _run(self._gates, task, launch)


class _Spawn:
    """A spawn under way: its gates, None once a registration took them."""

    __slots__ = ("gates",)

    def __init__(self, gates: Gates) -> None:
        self.gates: Gates | None = gates


# In a spawn through a Pool, an After or a Group: the gates its task is to pass
_spawning: contextvars.ContextVar[_Spawn | None] = contextvars.ContextVar(
    "appinfra_runtime_gates", default=None
)


def gated_spawn(
    gate: Gate,
    spawn: Callable[[], T],
    *,
    admit: Admit | None = None,
    holds: bool = True,
) -> T:
    """The task *spawn* spawns, past *gate*: after those of the spawn this
    is in, if any. *admit* may refuse it, if *gate* is the one spawned
    through; one that never *holds* a task is not.

    Raises:
        RuntimeError: *spawn* spawned no task in its own context, as a
            spawner that spawns on another thread does: the task passed no
            gate, and is cancelled.
    """
    outer = _spawning.get()
    if outer is not None and outer.gates is not None:
        before = outer.gates
        outer.gates = before.with_gate(gate, admit, holds)
        try:
            return spawn()  # the outer gated_spawn() checks the spawn
        except BaseException:
            outer.gates = before  # a spawn made in its place passes these
            raise
    own = _Spawn(Gates([]).with_gate(gate, admit, holds))
    token = _spawning.set(own)
    try:
        task = spawn()
    finally:
        _spawning.reset(token)
    if own.gates is not None:
        # Launched already, by the spawner's other thread: no gate holds it,
        # and the caller gets no handle to it
        task.cancel()
        raise RuntimeError(
            "the spawner launched the task outside its spawn() call: "
            "no gate can hold it, and it is cancelled"
        )
    return task


def take_gates() -> Gates | None:
    """The gates of the spawn under way, once: what it spawns along the way,
    and what the task spawns, passes none of them. None if it has none."""
    spawning = _spawning.get()
    if spawning is None:
        return None
    # The task's context, copied at its spawn, keeps *spawning*: not the gates
    gates, spawning.gates = spawning.gates, None
    return gates


def put_back(gates: Gates | None) -> None:
    """Undo the take_gates() that gave *gates*, its spawn refused: one made in
    its place passes them."""
    spawning = _spawning.get()
    if spawning is not None and gates is not None:
        spawning.gates = gates


def _run(gates: list[Gate], task: Task, launch: Callable[[], object]) -> None:
    """Have *task* pass *gates* in turn, then call *launch*."""
    if not gates:
        launch()
        return
    rest = gates[1:]
    gates[0](task, lambda: _run(rest, task, launch))
