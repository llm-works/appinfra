# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's worker processes: started, ready or late, retired and
ended. What their jobs are is the Board's (board.py)."""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..chan import Chan
from ..core.task import SpawnsFor, Target, Task, TaskDone
from ..errors import NotRunningError, WorkerNotReadyError
from .job import _Job
from .policy import Lane, Load, Policy, WorkerLoad
from .worker import CLOSE, JOB, Control, Job

# Shared workers in a row that end before they are ready, none ready between,
# at which the scheduler stops: whatever kills them is not going away, and the
# policy's min_workers would be started again and again. A dedicated worker is
# not counted: its death fails its own job
_UNSTARTED_LIMIT = 3


def _now() -> float:
    """The fleet's clock: ready deadlines, idleness and the load's time."""
    return time.monotonic()


class _WorkersNeverReadyError(Exception):
    """Ends the serving task: workers keep ending before they are ready."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"{_UNSTARTED_LIMIT} workers ended before they were ready")
        self.cause = cause  # what ended the last of them


class _RuntimeClosingError(Exception):
    """The scheduler's runtime refused a worker: it is shutting down or has
    failed, which stops every task; either way, a stop."""


class _Worker:
    """A worker process as the Fleet holds it."""

    def __init__(
        self,
        wid: int,
        task: Task,
        async_lane: Chan[Job],
        control: Chan[Control],
        dedicated_job: _Job | None,
    ) -> None:
        self.id = wid
        self.task = task
        self.async_lane = async_lane
        self.control = control
        # The target=Target.ISOLATED job it was started for, which alone runs on it
        self.dedicated_job = dedicated_job
        self.running = dict.fromkeys(Lane, 0)  # how many jobs it has
        self.jobs: set[int] = set()  # sent to it, or once it is ready
        self.lost: set[int] = set()  # those that were lost and run on
        self.ready = False
        self.retiring = False
        self.idle_since: float | None = None
        self.started_at = _now()  # its ready deadline counts from here
        self.late_error: WorkerNotReadyError | None = None  # once killed as late

    def load(self) -> WorkerLoad:
        """It, as a Load shows it."""
        return WorkerLoad(
            self.id,
            self.ready,
            dict(self.running),
            self.idle_since,
            dedicated=self.dedicated_job is not None,
        )

    def send(self, lane: Lane, job: Job) -> None:
        """Hand *job* over without waiting: a sync one on the control Chan,
        an async one on the lane."""
        if lane is Lane.SYNC:
            self.control.send((JOB, job), timeout=0)
        else:
            self.async_lane.send(job, timeout=0)

    def take(self, job: _Job) -> None:
        """*job* is given to it."""
        self.jobs.add(job.id)
        self.running[job.lane] += 1
        self.idle_since = None

    def release(self, job: _Job) -> None:
        """*job* has ended, or is not sent to it after all."""
        self.running[job.lane] -= 1
        self.jobs.discard(job.id)
        self.lost.discard(job.id)
        if not self.jobs:
            self.idle_since = _now()

    def close(self) -> None:
        """Send it no more jobs: it ends the jobs it has, then exits."""
        self.async_lane.close()
        self.control.send((CLOSE, None), timeout=0)


class Fleet:
    """The workers of one Scheduler, by id in ``workers``; changed on the
    dispatcher's task alone."""

    def __init__(
        self,
        lg: Logger,
        rt: SpawnsFor,
        *,
        policy: Policy,
        name: str,
        events: Chan[Any],
        spawner: SpawnsFor,
        worker: Callable[..., None],
    ) -> None:
        """Workers are process tasks of *rt* that run *worker* and report on
        *events*; what a job there spawns goes to *spawner*."""
        self._lg = lg
        self._runtime = rt
        self._policy = policy
        self._name = name
        self._events = events
        self._spawner = spawner
        self._worker = worker
        self._ids = itertools.count(1)
        self.workers: dict[int, _Worker] = {}
        self._by_task: dict[int, int] = {}  # a worker's task id: its worker id
        self._unstarted = 0  # workers in a row that ended before ready

    @staticmethod
    def now() -> float:
        """The time on the fleet's clock."""
        return _now()

    def start(self, dedicated_job: _Job | None = None) -> _Worker:
        """Start a worker, for *dedicated_job* alone if not None."""
        wid = next(self._ids)
        async_lane: Chan[Job] = Chan(None)
        control: Chan[Control] = Chan(None)
        task = self._spawn(wid, async_lane, control)
        w = _Worker(wid, task, async_lane, control, dedicated_job)
        self.workers[wid] = w
        self._by_task[task.id] = wid
        self._lg.trace(
            "worker started",
            extra={
                "worker": wid,
                "task_id": task.id,
                "dedicated_to": None
                if dedicated_job is None
                else dedicated_job.task_id,
            },
        )
        return w

    def _spawn(self, wid: int, async_lane: Chan[Job], control: Chan[Control]) -> Task:
        """Spawn worker *wid*'s process task on the scheduler's runtime."""
        # The scheduler is its spawner: what a job there spawns with a target
        # other than LOCAL is a job of the scheduler. Only jobs run there
        events = self._events
        args = (wid, async_lane, control, events)
        name, lg = f"{self._name}-worker-{wid}", f"worker-{wid}"
        try:
            return self._runtime._spawn_for(
                self._spawner, self._worker, args, name, events, Target.ISOLATED, lg
            )
        except NotRunningError as e:  # only this refusal: shutting down, or failed
            raise _RuntimeClosingError from e

    def ready(self, wid: int) -> _Worker | None:
        """Mark worker *wid* ready, and return it; None if it is gone, or was
        killed as late: it ends instead."""
        w = self.workers.get(wid)
        if w is None or w.late_error is not None:
            return None
        w.ready, w.idle_since = True, None if w.jobs else _now()
        self._lg.trace("worker ready", extra={"worker": w.id})
        if w.dedicated_job is None:
            self._unstarted = 0
        return w

    def ended(self, end: TaskDone) -> _Worker | None:
        """Take out the worker whose task ended with *end*; None if it is none."""
        wid = self._by_task.pop(end.task_id, None)
        return self.workers.pop(wid, None) if wid is not None else None

    def count_unready(self, w: _Worker, error: BaseException) -> None:
        """Count *w*, ended before it was ready, toward _UNSTARTED_LIMIT; a late
        one only while no shared worker is ready."""
        if w.late_error is not None and self.serving():
            return  # slow to start, beside one that did
        if w.dedicated_job is None and not w.ready and not w.retiring:
            self._unstarted += 1
            if self._unstarted >= _UNSTARTED_LIMIT:
                raise _WorkersNeverReadyError(error)

    def serving(self) -> bool:
        """True if a shared worker is ready and not retiring."""
        return any(
            w.ready and not w.retiring and w.dedicated_job is None
            for w in self.workers.values()
        )

    def unready(self) -> list[_Worker]:
        """The workers starting that a ready deadline still applies to: one
        retired before it was ready too, which may hang in its start."""
        return [
            w for w in self.workers.values() if not w.ready and w.late_error is None
        ]

    def _deadline(self, w: _Worker) -> float:
        """When *w* must be ready by, on _now()'s clock."""
        return w.started_at + self._policy.ready_timeout

    def late(self) -> list[_Worker]:
        """The workers starting that are past their ready deadline."""
        now = _now()
        return [w for w in self.unready() if now >= self._deadline(w)]

    def ready_waits(self) -> list[float]:
        """Seconds until each starting worker's ready deadline."""
        now = _now()
        return [self._deadline(w) - now for w in self.unready()]

    def kill_overdue(self, late: list[_Worker]) -> None:
        """Kill each worker of *late*, past its ready deadline."""
        for w in late:
            timeout = self._policy.ready_timeout
            w.late_error = WorkerNotReadyError(
                f"worker {w.id} was not ready within {timeout} s"
            )
            self._lg.warning("worker not ready in time", extra={"worker": w.id})
            w.task.kill()

    def kill_unready(self) -> None:
        """Kill each worker not ready, as no job is to come: it runs none yet,
        and its start, its imports among it, hears no stop."""
        for w in self.unready():
            w.task.kill()

    def kill_all(self) -> None:
        """Hard-stop every worker still running: the scheduler's kill is theirs."""
        for w in list(self.workers.values()):
            if w.task.alive():
                w.task.kill()

    def kill_if_only_lost(self, w: _Worker) -> None:
        """Kill *w* if lost jobs are all it still runs: nothing else ends them."""
        if w.lost and w.jobs <= w.lost:
            w.task.kill()

    def retire(self, load: Load) -> None:
        """Close the shared workers the policy retires at *load*; not one with
        jobs it is still to be sent, which would come after its close."""
        for wid in self._policy.retire(load):
            w = self.workers.get(wid)
            if w is not None and w.dedicated_job is None and (w.ready or not w.jobs):
                self.close(w)

    def close(self, w: _Worker) -> None:
        """Retire *w*, once: it drains what it was sent, then exits."""
        if w.retiring:
            return
        w.retiring = True
        self._lg.trace("worker retired", extra={"worker": w.id})
        w.close()
