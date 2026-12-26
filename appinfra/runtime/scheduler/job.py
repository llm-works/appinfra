# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A job in the scheduling process: _Job, as the scheduler carries it, and
its Task, a handle with no call of its own. The handle submits the job and
its stops as events to the scheduler's serving task, and ends as that task
settles it."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import math
import threading
from collections.abc import Callable
from typing import Any, Protocol

from ...log import Logger
from ..chan import Chan, ClosedError
from ..chan.chan import Pickled
from ..chan.stop import StopSignal
from ..chan.waiter import on_io
from ..core.ends import _noop
from ..core.kind import TaskKind
from ..core.sent import InScope
from ..core.task import _Task
from ..errors import SchedulerFullError, StoppedError
from .policy import _LIMITS, Lane, Policy
from .worker import _NO_CALL

# Events of a job's handle to the scheduler's serving task
SUBMIT = "submit"  # (SUBMIT, job): give it to a worker
# (STOP, job id, TOLD_CANCEL or TOLD_KILL, the cancel: _Task.cancel_to_send())
STOP = "stop"

# How far a job was told to stop (_Job.told)
TOLD_CANCEL, TOLD_KILL = 1, 2

# What a stopped job ends with when its stop itself ended it: neither a
# result nor an error of its own
STOPS = (asyncio.CancelledError, StoppedError)

# What a job ends with, or spawn() raises, once the scheduler has stopped
STOPPED = "the scheduler is stopped"

# Guards a handle's settle(), which the serving task and a kill may race, and
# what it reads: taken for a moment, never across a call
_SETTLING = threading.Lock()


class Room:
    """The places a Scheduler has for one lane's tasks: its policy's limit in
    each of max_workers workers. A task holds one from its launch until its
    call has ended, a lost one's too. From any thread."""

    __slots__ = ("_lock", "_left", "_full")

    def __init__(self, policy: Policy, lane: Lane) -> None:
        limit, workers = policy._limit(lane), policy.max_workers
        self._lock = threading.Lock()  # as _SETTLING: never across a call
        self._left: float = math.inf if limit is None else limit * workers
        self._full = (
            f"the scheduler is full: max_workers={workers}, {_LIMITS[lane]}={limit}"
        )

    def take(self) -> None:
        """Take a place; SchedulerFullError if none is left."""
        with self._lock:
            left = self._left
            if left:
                self._left = left - 1
        if not left:
            raise SchedulerFullError(self._full)

    def give_back(self) -> None:
        """A place taken is free again."""
        with self._lock:
            self._left += 1


class Settles(Protocol):
    """What a job's outcome ends: its Task's handle."""

    stop: StopSignal  # set once its Task is cancelled or killed

    def settle(self, result: Any, error: BaseException | None) -> None:
        """End with *result* or *error*, once."""
        ...

    def accept(self) -> None:
        """A worker has the job; never waits."""
        ...

    def begin(self) -> bool:
        """A worker is about to get the job; False if its Task's stop came
        first: it is not sent, and ends as stopped."""
        ...


class _Job:
    """A job, from spawn() to its outcome: its worker once given to one."""

    __slots__ = (
        "id",
        "call",
        "coroutine",
        "lane",
        "isolated",
        "lg_suffix",
        "name",
        "scope",
        "task_id",
        "handle",
        "worker",
        "sent",
        "told",
    )

    def __init__(
        self,
        jid: int,
        call: Pickled,
        *,
        coroutine: bool,
        lane: Lane,
        isolated: bool,
        lg_suffix: str | None,
        name: str | None,
        scope: InScope | None,
    ) -> None:
        self.id = jid  # the scheduler's own: its Task's is task_id
        self.call = call  # its function and arguments, pickled at spawn()
        self.coroutine = coroutine  # its function's call makes one, or an async gen
        self.lane = lane
        self.isolated = isolated  # on a worker of its own, started for it
        self.lg_suffix = lg_suffix  # spawn()'s derive_lg
        self.name = name  # spawn()'s, its call's in the worker too
        self.scope = scope  # its Task's, if in one
        # Its Task's handle and id, set as the handle is made: what ends with
        # the job's outcome, and what the scheduler logs it by
        self.handle: Settles | None = None
        self.task_id: int | None = None
        self.worker: int | None = None
        self.sent = False  # to that worker, once it is ready
        # What its worker was told last: nothing, TOLD_CANCEL or TOLD_KILL,
        # each sent once
        self.told = 0

    def handed_to(self, handle: Settles) -> _Job:
        """A copy whose outcome goes to *handle*: of a job no worker has yet."""
        job = copy.copy(self)
        job.handle = handle
        return job


class _JobTask(_Task):
    """The handle of a job: no thread and no coroutine of its own."""

    __slots__ = (
        "_events",
        "_job",
        "_room",
        "_has_place",
        "_sched_stopped",
        "_done",
        "_sent",
        "_settled",
        "kind",
    )

    # Killed before a worker has the job (begin()), it ends as stopped
    claims_start = True

    # Its worker reports a stop as either
    stop_signals = STOPS

    # Placed once a worker has the job
    accepted_at_spawn = False

    def __init__(
        self,
        lg: Logger,
        events: Chan[Any],
        job: _Job,
        room: Room | None,
        sched_stopped: Callable[[], bool],
        on_end: Callable[[_Task], None],
        task_id: int,
        stop: StopSignal,
    ) -> None:
        """The handle of *job*, not yet submitted on *events*; see _Task.
        *room*: what its launch takes a place in, None for an ISOLATED one.
        *sched_stopped*: whether its scheduler was told to stop, or failed."""
        super().__init__(lg, on_end, task_id, job.name, _noop, (), stop)
        # Its function's, in its worker, on one of its own (isolated) too
        self.kind = TaskKind.LOOP if job.coroutine else TaskKind.THREAD
        self._events = events
        self._job = job
        self._room = room
        self._has_place = False  # in it; under _SETTLING
        self._sched_stopped = sched_stopped
        job.handle, job.task_id = self, task_id
        self._done = threading.Event()  # set once the handle has ended
        self._sent = 0  # the hardest stop sent: TOLD_CANCEL or TOLD_KILL
        self._settled = False  # under _SETTLING: settle() has begun

    def launch(self) -> None:
        """Submit the job, unless its stop is set or the scheduler gone;
        SchedulerFullError if there is no room for it. Under the runtime's
        lock, or outside it as discard(): nothing here ends the task."""
        if not self.stop.is_set():
            if self._room is not None:
                self._take_place(self._room)
            with contextlib.suppress(ClosedError):
                self._events.send((SUBMIT, self._job), timeout=0)
                return
        self.post(self._never_ran)

    def _take_place(self, room: Room) -> None:
        """Take a place in *room*, for settle() to give back: at once if a
        kill has settled the handle meanwhile."""
        room.take()
        with _SETTLING:
            settled = self._settled
            self._has_place = not settled
        if settled:
            room.give_back()

    def cancel(self) -> None:
        """Set the stop, and have the serving task stop the job."""
        # The stop first: the job's end may be settled before this returns
        self.stop.set()
        self._tell(TOLD_CANCEL)

    def hard_stop(self) -> None:
        """Set the stop, and have the serving task kill the job."""
        self.stop.set()
        self._tell(TOLD_KILL)

    def lost_at_kill(self) -> bool:
        """Never: its worker is told first, whatever it runs as there."""
        return False

    def cancelled_so_far(self) -> bool:
        """Also once its scheduler stopped or failed, which ends all it has."""
        return super().cancelled_so_far() or self._sched_stopped()

    def _tell(self, level: int) -> None:
        """Send the stop *level*, once, a cancel with the cancel that reached
        the handle; dropped once the scheduler is gone."""
        if self._sent < level:
            ctx = self.cancel_to_send() if level == TOLD_CANCEL else None
            with contextlib.suppress(ClosedError):
                self._events.send((STOP, self._job.id, level, ctx), timeout=0)
            # Only now: a kill that skips the send gives the job's place back
            # next, and a SUBMIT for that must come after the STOP. Two at once
            # may each send one: the scheduler ignores the second
            self._sent = level

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the handle to end; False if it has not."""
        return self._done.wait(timeout)

    def is_running(self) -> bool:
        """True until the handle has ended."""
        return not self._done.is_set()

    def begin(self) -> bool:
        """Settles.begin(): claim the job's start, which a kill then cannot
        call off; False if its stop came first."""
        return self._start_call() is not None

    def _called_off(self) -> None:
        """_Task._called_off(): killed before a worker had the job."""
        self.settle(None, StoppedError("the task was stopped"))

    def settle(self, result: Any, error: BaseException | None) -> None:
        """End the handle with how the job ended, once: a later outcome is dropped."""
        with _SETTLING:
            if self._settled:
                return
            self._settled = True
            has_place = self._has_place
        # Before the end is told: a task a Pool launches for it finds the place
        if has_place and self._room is not None:
            self._room.give_back()
        self.result = result
        if error is not None:
            self._raised(error)
        self._end()

    def _end(self) -> None:
        """_Task._end(): also of one that was refused a place as launched."""
        # Its worker ran a copy: a Task kept holds none of the job's inputs
        self._job.call = _NO_CALL
        try:
            super()._end()
        finally:  # ended even if reporting the end raises
            self._done.set()

    @on_io
    def _never_ran(self) -> None:
        """rt-io: the job was never submitted; end the handle as stopped."""
        self.settle(None, StoppedError(STOPPED))
