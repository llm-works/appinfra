# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task a process task's child spawns itself and the main runtime holds too,
one in a Scope of the main process or spawned by a Scheduler's job: the child
asks for it (Joined), and the handle there stops it and ends with it
(JoinedTask).

The child runs it for that handle (Runner), with Task frames on its link. The
main runtime holds a handle for every Join it decodes, one its Scope refuses
included if it has a done: that handle alone sends on a done of another
process than the child."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass

from ....log import Logger
from ...chan import Chan, ClosedError
from ...chan.stop import StopSignal
from ...chan.waiter import on_io
from ..kind import TaskKind
from ..sent import InScope
from ..task import Task, TaskDone
from .controls import Answer, Crossing, ask, child_side, tell
from .frames import TaskEnd, TaskFrame, TaskStop, TaskUnspawned, unknown
from .handle import CANCEL, Handle, Handles
from .runner import Runner

# The ask a joined task's request travels as: handled in order, before the
# link ends
JOIN = "join"


@dataclass(frozen=True, slots=True)
class Join:
    """A child's request that the main runtime hold task *key*, one that runs
    in the child as *kind*, in the Scope of task *asker*, or in none if None.
    *view*, *done*: as a Spawn's."""

    key: int
    name: str | None
    kind: TaskKind
    asker: int | None
    view: InScope | None
    done: Chan[TaskDone] | None


class JoinedTask(Handle):
    """In the main process: the handle of a task a child spawned itself
    (Joined). It ends as that task does, or with the child; its outcome is
    told only on a done it was given, never by the handle."""

    __slots__ = ("_crossing",)

    # Whatever it holds: told (None, None, stopped) and whether a cancel had
    # reached it, or with a done the outcome, kept only to be sent on that done
    tells_outcome = False

    def __init__(
        self,
        shared: Handles,
        crossing: Crossing,
        stop: StopSignal,
        request: Join,
    ) -> None:
        """The handle of the task *request* asks to hold, whose child's run is
        *crossing*."""
        super().__init__(shared, stop, request.key, request.name, request.kind)
        self._crossing = crossing

    def launch(self) -> None:
        """Follow the task's end. Under the runtime's lock, as RemoteTask's."""
        self._take_call()
        if not self._crossing.receivers.add(self.id, self):
            self._shared.io.call_soon(self._let_go)  # the child is gone already

    def _send_stop(self, frame: TaskStop) -> None:
        """Send the child *frame*; dropped once the link has ended."""
        self._crossing.send(frame)

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: the child told how the task ended, or that it never spawned."""
        if isinstance(frame, TaskEnd):
            self._told_end(frame, self._crossing.endpoint)
        elif isinstance(frame, TaskUnspawned):
            self._unspawned()
        else:
            raise unknown(frame)

    @on_io
    def link_ended(self) -> None:
        """rt-io: the child is gone, and the task with it: it ends as stopped,
        posted, so that what its end raises ends no other handle's."""
        self._shared.io.call_soon(self._let_go)

    def _complete(self) -> None:
        self._crossing.receivers.remove(self.id)
        super()._complete()

    def _unspawned(self) -> None:
        """Its spawn in the child raised: there is no task, so the handle ends,
        as one told so, sending nothing on its done."""
        self.done_chan = None
        self._told((None, None, False))


class Joined:
    """In the child: a task it spawns itself, whose handle in the main process
    stops it and ends with it (JoinedTask). The child runs it for that handle;
    with no done of another process, it tells only whether the task's stop
    ended it, and whether a cancel had reached it."""

    __slots__ = ("_lg", "_key", "_runner", "_io", "_answer")

    def __init__(
        self,
        lg: Logger,
        key: int,
        name: str | None,
        kind: TaskKind,
        asker: int | None,
        view: InScope | None,
        done: Chan[TaskDone] | None,
    ) -> None:
        """Have the main runtime hold task *key*, to be spawned once this
        returns; *asker*, *view*, *done*: as Join's. Never waits: held()
        does."""
        self._lg, self._key = lg, key
        side = child_side()
        self._io, self._answer = side.io, threading.Event()
        # Done of another process: the main runtime's handle sends its outcome
        self._runner = Runner(lg, key, side, outcome=done is not None, owned=False)
        request = Join(key, name, kind, asker, view, done)
        # Before the runner is registered: one past a frame raises, keeping none
        data, handed = side.endpoint.encode_handed(request)
        self._runner.register()  # once the link has ended, nothing comes
        try:
            ask(JOIN, data, self._answered, handed)
        except ClosedError:  # the link ended: the task stops with the child
            side.endpoint.unsent(handed)
            self._answer.set()

    @on_io
    def _answered(self, answer: Answer | None) -> None:
        """rt-io: refused, as by a runtime that stops: the task is to stop."""
        try:
            if answer is not None and answer.error is not None:
                self._lg.warning(
                    "task stopped: the main runtime cannot hold it",
                    extra={"task_id": self._key, "error": answer.error},
                )
                self._runner.stop_at(CANCEL, None)
        finally:
            self._answer.set()

    def held(self) -> None:
        """Wait, off rt-io, until the main runtime has answered the Join, or
        the link has ended."""
        if not self._io.on_thread():
            self._answer.wait()

    def follow(self, task: Task) -> None:
        """*task* was spawned: run it for its handle."""
        self._runner.follow(task)

    def unspawned(self) -> None:
        """The task was not spawned after all: end its handle, which sends no
        end on a done."""
        self._runner.unregister()
        with contextlib.suppress(ClosedError):  # the link ended: it ends too
            tell(TaskUnspawned(self._key))
