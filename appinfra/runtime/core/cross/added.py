# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task in a Scope made in a process task's child, spawned in another
process by one of that Scope's tasks: the main runtime tells the child
(Adding), whose Scope holds a handle of it (AddedTask)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable

from ....log import Logger
from ...chan import ClosedError
from ...chan.stop import StopSignal
from ..task import Task
from .controls import Added, Crossing, ask, child_receivers, tell
from .frames import TaskStop
from .handle import CANCEL, Handles
from .remote import ChildHandle, follow_placed
from .runner import Runner

# The Ask of when_told(), which the main runtime answers with nothing
TOLD = "told"


class AddedTask(ChildHandle):
    """In the child: the handle of a task an Added names. It ends as that task
    does; its outcome is not told."""

    __slots__ = ()

    tells_outcome = False

    def __init__(self, shared: Handles, stop: StopSignal, added: Added) -> None:
        super().__init__(shared, stop, added.key, added.name, added.kind)

    def launch(self) -> None:
        """Follow the task. Under the runtime's lock, as RemoteTask's."""
        self._take_call()
        if not child_receivers().add(self.id, self):
            self._shared.io.call_soon(self._let_go)  # the link has ended


def refuse_added(added: Added) -> None:
    """In the child: have the main runtime cancel the task of *added*, which
    no Scope here takes."""
    with contextlib.suppress(ClosedError):  # it cancels it then
        tell(TaskStop(added.key, CANCEL))


def when_told(fn: Callable[[], None]) -> None:
    """In the child: call *fn* once it has handled every Added sent before the
    main runtime answers this, or its link has ended; never waits."""
    try:
        ask(TOLD, None, lambda _: fn())
    except ClosedError:
        fn()


class Adding:
    """In the main process: one task in the Scopes of several children, each
    told of it before its launch. It is run for the handle in each, and
    cancelled once one of them is gone, as every task of a Scope made there."""

    __slots__ = ("_runs",)

    def __init__(self, lg: Logger, crossings: Iterable[Crossing], added: Added) -> None:
        """Tell the child of each of *crossings* of *added*; never waits."""
        self._runs: list[tuple[Runner, Crossing]] = []
        for crossing in crossings:
            side = crossing.side
            runner = Runner(lg, added.key, side, outcome=False, owned=True)
            if runner.register():  # before the frame: a refusal answers it
                crossing.send(added)
            else:  # the child is gone already
                runner.link_ended()
            self._runs.append((runner, crossing))

    def follow(self, task: Task) -> None:
        """*task* was spawned: run it for its handles."""
        for runner, crossing in self._runs:
            follow_placed(runner, crossing, task)

    def unspawned(self) -> None:
        """The task was not spawned after all: end its handles."""
        for runner, _ in self._runs:
            runner.unspawned()
