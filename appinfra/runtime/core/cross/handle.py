# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The side of a run's link that holds a task running on the other side: its
handle (Handle), what a runtime's handles share (Handles), and what a handle
is told (Told). The side the task runs on is runner.py's."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Final, Literal

from ....log import Logger
from ...chan.endpoint import Endpoint
from ...chan.io import IO
from ...chan.link import describe
from ...chan.stop import StopSignal
from ...chan.waiter import on_io
from ..ends import _noop, in_process_of, not_sent, note_trace
from ..kind import TaskKind
from ..task import _Task
from .frames import TaskEnd, TaskStop

# How a task's call ended, to its handle: result, error and whether its stop
# ended it. None in its place: the task's process lost it
Ended = tuple[Any, BaseException | None, bool]

# Told a handle ahead of any end: the main runtime has placed its task
ACCEPTED: Final = "accepted"

# What a handle is told: ACCEPTED, an end, or None for a loss
Told = Ended | Literal["accepted"] | None

# The stops a handle has sent, the last one never sent: it let its task go
CANCEL, KILL, LET_GO = 1, 2, 3


def not_told(error: BaseException) -> Ended:
    """The end that says why the task's own could not cross: *error*."""
    return None, not_sent(describe(error)), False


class Handles:
    """What a runtime's handles of tasks in another process share: its
    logger, rt-io, and what ends a task and loses one."""

    __slots__ = ("lg", "io", "on_end", "lose")

    def __init__(
        self,
        lg: Logger,
        io: IO,
        on_end: Callable[[_Task], None],
        lose: Callable[[_Task], None],
    ) -> None:
        """*on_end* and *lose* are the runtime's: a task's end, and the loss
        of one."""
        self.lg, self.io, self.on_end, self.lose = lg, io, on_end, lose


class Handle(_Task):
    """The handle of a task in another process: its cancel and kill go to
    that process (_send_stop()), and it ends as it is told (_told())."""

    __slots__ = ("_shared", "_done", "_sent", "kind")

    lost_elsewhere = True

    def __init__(
        self,
        shared: Handles,
        stop: StopSignal,
        key: int,
        name: str | None,
        kind: TaskKind,
    ) -> None:
        """The handle of task *key*, named *name*, which runs as *kind*; see
        _Task for *stop*."""
        super().__init__(shared.lg, shared.on_end, key, name, _noop, (), stop)
        self._shared = shared
        self.kind = kind
        self._done = threading.Event()  # set once the handle has ended
        self._sent = 0  # the hardest stop sent: CANCEL, KILL or LET_GO

    def _send_stop(self, frame: TaskStop) -> None:
        """Send the task's process *frame*; never waits."""
        raise NotImplementedError

    def cancel(self) -> None:
        """Have the task's process cancel it, with the cancel that reached
        it here, and set the stop."""
        if self._sent < CANCEL:
            self._sent = CANCEL
            self._send_stop(TaskStop(self.id, CANCEL, self.cancel_to_send()))
        self.stop.set()

    def hard_stop(self) -> None:
        """Have the task's process kill it, and set the stop."""
        try:
            self.cancel()
        finally:
            if self._sent < KILL:
                self._sent = KILL
                self._send_stop(TaskStop(self.id, KILL))

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the handle to end; False if it has not."""
        return self._done.wait(timeout)

    def is_running(self) -> bool:
        """True until the handle has ended."""
        return not self._done.is_set()

    @on_io
    def _told(self, told: Told) -> None:
        """rt-io: the task's process lost it, its call still running, or its
        call ended; for one lost, the late end, which frees what it held.
        Ahead of those, that it was placed."""
        if told == ACCEPTED:
            self.accept()
            return
        if self._done.is_set():
            return
        if told is None:
            self._shared.lose(self)
            return
        self.result, error, self.stopped = told
        if error is not None and not self.stopped:
            self.exception, self.exception_tb = error, error.__traceback__
        self._complete()

    @on_io
    def _told_end(self, frame: TaskEnd, endpoint: Endpoint) -> None:
        """rt-io: _told() what *frame* tells; a cancel that came there, through
        another handle of the task, counts here too."""
        self.ended_cancelled = self.ended_cancelled or frame.cancelled
        self._told(self._decoded(frame, endpoint))

    def _decoded(self, frame: TaskEnd, endpoint: Endpoint) -> Told:
        """What *frame* tells, its error noted with the traceback sent apart;
        one that does not decode here is logged, and told as a failure that
        says so: how the task ended is not known here."""
        try:
            told: Told = endpoint.decode(frame.data)
        except Exception as e:
            self._shared.lg.warning(
                "task end cannot be decoded",
                extra={"task_id": self.id, "exception": e},
            )
            return not_told(e)
        if frame.trace is not None and isinstance(told, tuple) and told[1] is not None:
            where = in_process_of(self.id)
            note_trace(self._shared.lg, told[1], self.id, where, frame.trace)
        return told

    @on_io
    def _let_go(self) -> None:
        """rt-io: end the handle as stopped, whatever the task does."""
        if not self._done.is_set():
            self.stopped = True
            self._complete()

    @on_io
    def _complete(self) -> None:
        """rt-io: end the handle, once; ended even if reporting the end raises."""
        try:
            self._end()
        finally:
            self._done.set()
