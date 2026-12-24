# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The side of a run's link a task runs on, for its handle on the other side
(handle.py): a task the main runtime spawns for a child (remote.py), one a
child spawns in a Scope of the main process (joined.py), or one spawned
elsewhere in a Scope made in a child (added.py)."""

from __future__ import annotations

import functools
import threading

from ....log import Logger
from ...chan.codec import MAX_PAYLOAD
from ...chan.waiter import on_io
from ..cancel.timeout import TimeoutContext
from ..ends import bounded, trace_of
from ..task import Task, TaskDone
from .controls import LinkSide
from .frames import TaskEnd, TaskFrame, TaskStop, unknown
from .handle import CANCEL, KILL, Told, not_told


class Runner:
    """The side of a run's link a task runs on: it stops the task as its
    handle on the other side asks (TaskStop), and tells that handle how the
    task ended (TaskEnd): its loss first, then how its call ended, the
    error's traceback sent apart. With *outcome* False, neither its result nor
    its error. *owned*, the task is cancelled once the link ends. A stop asked
    before the task is followed is kept for it."""

    __slots__ = (
        "_lg",
        "_key",
        "_side",
        "_outcome",
        "_owned",
        "_lock",
        "_task",
        "_level",
        "_ctx",
    )

    def __init__(
        self, lg: Logger, key: int, side: LinkSide, *, outcome: bool, owned: bool
    ) -> None:
        self._lg, self._key, self._side = lg, key, side
        self._outcome, self._owned = outcome, owned
        self._lock = threading.Lock()  # guards _task, _level and _ctx
        self._task: Task | None = None  # once followed
        # The hardest stop asked before it was followed, and a cancel's context
        self._level = 0
        self._ctx: TimeoutContext | None = None

    def register(self) -> bool:
        """Have the handle's frames reach this runner; False once the link
        has ended."""
        return self._side.receivers.add(self._key, self)

    def unregister(self) -> None:
        """Have no more frames reach it."""
        self._side.receivers.remove(self._key)

    @on_io
    def control(self, frame: TaskFrame) -> None:
        """rt-io: the handle asked a stop."""
        if not isinstance(frame, TaskStop):
            raise unknown(frame)
        self.stop_at(frame.level, frame.ctx)

    def link_ended(self) -> None:
        """The link ended: an owned task is cancelled, posted, so that what
        the cancel raises stops no other's; any other runs on."""
        if self._owned:
            cancel = functools.partial(self.stop_at, CANCEL, None)
            self._side.io.call_soon(cancel)

    @on_io
    def stop_at(self, level: int, ctx: TimeoutContext | None) -> None:
        """rt-io: stop the task at *level*, a cancel as *ctx* (None: this
        side's default) or a kill; once it is followed, if it is not yet."""
        with self._lock:
            task = self._task
            if task is None:
                if level > self._level:
                    self._level, self._ctx = level, ctx
                return
        stop(task, level, ctx)

    def follow(self, task: Task) -> None:
        """*task* runs: stop it as asked, a stop asked before included, and
        tell its handle how it ends."""
        with self._lock:
            self._task, level, ctx = task, self._level, self._ctx
        if level:
            self._side.io.call_soon(functools.partial(stop, task, level, ctx))
        # Before its end is told: the return of one lost is never missed
        task._when_returned(functools.partial(self._returned, task))
        task._on_end(functools.partial(self._ended, task))

    def refused(self, error: BaseException) -> None:
        """The task was never spawned, as *error* says: tell its handle."""
        self._tell((None, error, False), None, cancelled=False)

    def unspawned(self) -> None:
        """The task was never spawned: end its handle, which tells no outcome."""
        self.unregister()
        self._tell((None, None, False), None, cancelled=False)

    def _ended(self, task: Task, end: TaskDone) -> None:
        """The task ended, or is lost, on any thread: no stop reaches it any
        more, and its handle is told of a loss."""
        self.unregister()
        if task.lost:
            self._tell(None, None, cancelled=True)

    def _returned(self, task: Task) -> None:
        """The task's call ended, on any thread, lost before or not: tell its
        handle how, the error as it is here, its traceback apart; without
        *outcome*, only whether its stop ended it and whether one had come."""
        t = task._t
        if t.lost:  # set before this runs: the handle hears of the loss first
            self._tell(None, None, cancelled=True)
        # Before it is marked ended, which a child's shutdown waits for: told
        # after, it could be lost. A cancel that comes in between is not told.
        # One followed only once it has ended: as its end settled it
        cancelled = t.ended_cancelled if t.ended else t.cancelled_so_far()
        if not self._outcome:
            self._tell((None, None, t.stopped), None, cancelled=cancelled)
            return
        error = t.exception
        trace = None if error is None else trace_of(error)
        self._tell((t.result, error, t.stopped), trace, cancelled=cancelled)

    def _tell(self, told: Told, trace: str | None, *, cancelled: bool) -> None:
        """Tell the handle *told*, with its error's *trace*, and whether the
        task was *cancelled* before; dropped once the link has ended. One that
        does not encode is logged, and told as a failure that says so."""
        endpoint = self._side.endpoint
        try:
            data, handing = endpoint.encode_handed(told)
        except Exception as e:
            self._lg.warning(
                "task end cannot be sent to the process that asked for it",
                extra={"task_id": self._key, "exception": e},
            )
            (data, handing), trace = endpoint.encode_handed(not_told(e)), None
        if trace is not None:  # one frame: the room the end leaves, 4 bytes a character
            trace = bounded(trace, (MAX_PAYLOAD - len(data)) // 4)
        # Dropped once the link has ended: what it hands on goes only with it
        self._side.send(TaskEnd(self._key, data, trace, cancelled), handing)


@on_io
def stop(task: Task, level: int, ctx: TimeoutContext | None) -> None:
    """rt-io: stop *task* as its handle asked: a cancel as *ctx*, this side's
    default if None, or a kill."""
    if level >= KILL:
        task.kill()
    elif ctx is None:
        task.cancel()
    else:
        task._cancel_as(ctx)
