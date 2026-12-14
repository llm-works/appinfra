# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task a process task's child spawns itself, in a Scope of the main
process: the child asks the main runtime to hold it (Joined), whose handle
there stops it and ends with it (JoinedTask).

Both travel as Task frames on the child's link, in order: the handle's stops
(TaskStop), the task's end, loss and late end (TaskEnd), and a spawn that
raised (TaskUnspawned). The main runtime holds a handle for every Join it
decodes, one its Scope refuses included if it has a done: that handle alone
sends on a done of another process than the child."""

from __future__ import annotations

import contextlib
import functools
import threading
from dataclasses import dataclass

from ....log import Logger
from ...chan import Chan, ClosedError
from ...chan.io import IO
from ...chan.stop import StopSignal
from ...chan.waiter import on_io
from ..ends import in_process_of, note_trace, trace_of
from ..sent import InScope
from ..task import Task, TaskDone, TaskKind
from .controls import (
    Answer,
    Crossing,
    TaskEnd,
    TaskFrame,
    TaskStop,
    TaskUnspawned,
    ask,
    child_endpoint,
    child_receivers,
    tell,
    unknown,
)
from .remote import _CANCEL, RemoteTasks, Told, _Handle, _not_told, _stop

# The ask a joined task's request travels as: handled in order, before the
# link ends
JOIN = "join"


@dataclass(frozen=True, slots=True)
class Join:
    """A child's request that the main runtime hold task *key*, one that runs
    in the child as *kind*, in the Scope of task *asker*. *view*, *done*: as
    a Spawn's."""

    key: int
    name: str | None
    kind: TaskKind
    asker: int
    view: InScope | None
    done: Chan[TaskDone] | None


class JoinedTask(_Handle):
    """In the main process: the handle of a task a child spawned itself, in a
    Scope here (Joined). It ends as that task does, or with the child; its
    outcome is told only on a done it was given, never by the handle."""

    __slots__ = ("_crossing",)

    # Whatever it holds: told (None, None, stopped), or with a done the
    # outcome, kept only to be sent on that done
    tells_outcome = False

    def __init__(
        self,
        shared: RemoteTasks,
        crossing: Crossing,
        stop: StopSignal,
        request: Join,
    ) -> None:
        """The handle of the task *request* asks to hold, whose child's run is
        *crossing*."""
        super().__init__(shared, stop, request, request.kind)
        self._crossing = crossing

    def launch(self) -> None:
        """Follow the task's end. Under the runtime's lock, as RemoteTask's."""
        self._take_call()
        if not self._crossing.receivers.add(self.id, self):
            self._shared.io.call_soon(self._let_go)  # the child is gone already

    def _send_stop(self, level: int) -> None:
        """Send the child a TaskStop; dropped once the link has ended."""
        self._crossing.endpoint.send_control(TaskStop(self.id, level))

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: the child told how the task ended, or that it never spawned."""
        if isinstance(frame, TaskEnd):
            self._told(self._decoded(frame))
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

    def _decoded(self, frame: TaskEnd) -> Told:
        """What *frame* tells, its error noted with the child's trace, as a
        remote task's is; one that does not decode here is logged, and told as
        a failure that says so."""
        try:
            told: Told = self._crossing.endpoint.decode(frame.data)
        except Exception as e:
            self._shared.lg.warning(
                "task end cannot be decoded",
                extra={"task_id": self.id, "exception": e},
            )
            return _not_told(e)
        if frame.trace is not None and isinstance(told, tuple) and told[1] is not None:
            note_trace(self._shared.lg, told[1], in_process_of(self.id), frame.trace)
        return told

    def _unspawned(self) -> None:
        """Its spawn in the child raised: there is no task, so the handle ends,
        as one told so, sending nothing on its done."""
        self.done_chan = None
        self._told((None, None, False))


class Joined:
    """In the child: a task it spawns itself, in a Scope of the main process,
    whose handle there stops it and ends with it (JoinedTask)."""

    __slots__ = ("_lg", "_key", "_sends_outcome", "_lock", "_task", "_level")

    def __init__(
        self,
        lg: Logger,
        key: int,
        name: str | None,
        kind: TaskKind,
        asker: int,
        view: InScope | None,
        done: Chan[TaskDone] | None,
    ) -> None:
        """Have the main runtime hold task *key*, to be spawned by task *asker*
        once this returns, in the Scope of that one; *view*, *done*: as
        Join's. Never waits."""
        self._lg, self._key = lg, key
        self._sends_outcome = done is not None  # for the TaskDone sent there
        # Guards _task and _level: a stop may come before the task is spawned
        self._lock = threading.Lock()
        self._task: Task | None = None  # once followed
        self._level = 0  # the hardest stop asked of it before it was followed
        child_receivers().add(key, self)  # once the link has ended, nothing
        request = Join(key, name, kind, asker, view, done)
        endpoint = child_endpoint()
        data, handed = endpoint.encode_handed(request)
        try:
            ask(JOIN, data, self._answered)
        except ClosedError:  # the link ended: the task stops with the child
            endpoint.unsent(handed)

    @on_io
    def _answered(self, answer: Answer | None) -> None:
        """rt-io: refused, as by a runtime that stops: the task is to stop."""
        if answer is not None and answer.error is not None:
            self._lg.warning(
                "task stopped: its scope cannot hold it",
                extra={"task_id": self._key, "error": answer.error},
            )
            self._stop_at(_CANCEL)

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: its handle asked a stop."""
        if not isinstance(frame, TaskStop):
            raise unknown(frame)
        self._stop_at(frame.level)

    def link_ended(self) -> None:
        """Nothing: the child's own stop stops the task."""

    def _stop_at(self, level: int) -> None:
        """rt-io: stop the task at *level*, or once it is followed."""
        with self._lock:
            task = self._task
            if task is None:
                self._level = max(self._level, level)
                return
        _stop(task, level)

    def follow(self, io: IO, task: Task) -> None:
        """*task* was spawned: stop it as its handle asks, and tell its end."""
        with self._lock:
            self._task, level = task, self._level
        if level:
            io.call_soon(functools.partial(_stop, task, level))
        task._when_returned(functools.partial(self._returned, task))
        task._on_end(functools.partial(self._ended, task))

    def _ended(self, task: Task, end: TaskDone) -> None:
        """The task ended, or is lost, on any thread: no stop reaches it any
        more, and its handle is told of a loss."""
        child_receivers().remove(self._key)
        if task.lost:
            self._send(None, None)

    def _returned(self, task: Task) -> None:
        """The task's call ended, on any thread, lost before or not: its
        outcome is told as it is, the error unannotated, as this process's
        own; without a done, only whether it was stopped."""
        t = task._t
        if t.lost:  # set before this runs: the handle hears of the loss first
            self._send(None, None)
        if not self._sends_outcome:
            self._send((None, None, t.stopped), None)
            return
        error = t.exception
        trace = None if error is None else trace_of(error)
        self._send((t.result, error, t.stopped), trace)

    def _send(self, told: Told, trace: str | None) -> None:
        """Tell the handle *told*, with its error's *trace*; nothing once the
        link has ended. One that cannot be encoded is logged, and told as a
        failure that says so."""
        endpoint = child_endpoint()
        try:
            data, handed = endpoint.encode_handed(told)
        except Exception as e:
            self._lg.warning(
                "task end cannot be sent to the process that asked for it",
                extra={"task_id": self._key, "exception": e},
            )
            (data, handed), trace = endpoint.encode_handed(_not_told(e)), None
        try:
            tell(TaskEnd(self._key, data, trace))
        except ClosedError:
            endpoint.unsent(handed)

    def unspawned(self) -> None:
        """The task was not spawned after all: end its handle, which sends no
        end on a done."""
        child_receivers().remove(self._key)
        with contextlib.suppress(ClosedError):  # the link ended: it ends too
            tell(TaskUnspawned(self._key))
