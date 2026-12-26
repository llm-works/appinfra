# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's jobs, each given to a worker as it comes. A job is a task's
call as the scheduler carries it: its lane and the worker it is placed on,
under an id of the scheduler's own."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ...log import Logger
from ..core.cancel.timeout import TimeoutContext
from ..errors import SchedulerFullError, StoppedError
from .fleet import Fleet, _Worker
from .job import TOLD_KILL, _Job
from .policy import Lane, Load, Policy
from .worker import CANCEL, FORGET, KILL, Job


class Board:
    """The jobs of one Scheduler, by id in ``jobs`` until each has ended;
    changed on the dispatcher's task alone. It places them on the workers of
    its Fleet, and ends each one's Task with its outcome, once."""

    def __init__(self, lg: Logger, policy: Policy, fleet: Fleet) -> None:
        """Jobs placed per *policy* on the workers of *fleet*."""
        self._lg = lg
        self._policy = policy
        self._fleet = fleet
        self.jobs: dict[int, _Job] = {}

    def load(self) -> Load:
        """The live workers, as they are now."""
        # One killed as late ends soon: it is given nothing more
        workers = self._fleet.workers.values()
        live = (w for w in workers if not w.retiring and w.late_error is None)
        return Load(Fleet.now(), tuple(w.load() for w in live))

    def first_task_ids(self) -> tuple[int, list[int]]:
        """How many jobs it has, and the task ids of the first, as _first_task_ids()."""
        return _first_task_ids(self.jobs.values())

    def submit(self, job: _Job) -> None:
        """Give *job* to a worker, an ISOLATED one to one started for it: at
        once if that is ready, else as it gets ready."""
        assert job.handle is not None  # set as its Task was made
        if job.handle.stop.is_set():  # cancelled before this was read: never sent
            self.finish(job, None, StoppedError("the task was stopped"))
            return
        self.jobs[job.id] = job
        self._lg.trace(
            "task submitted",
            extra={
                "task_id": job.task_id,
                "lane": job.lane.value,
                "isolated": job.isolated,
            },
        )
        w = self._fleet.start(job) if job.isolated else self._placed(job.lane)
        if w is None:
            full = "the scheduler is full: its policy found no worker with room"
            self.finish(job, None, SchedulerFullError(full))
            return
        job.worker = w.id
        w.take(job)
        if w.ready:
            self._send(job, w)

    def stop(self, jid: int, level: int, ctx: TimeoutContext | None) -> None:
        """Its Task was cancelled, as *ctx*, or killed: drop job *jid* if it
        was not sent to its worker yet, else tell that."""
        job = self.jobs.get(jid)
        if job is None:  # ended already
            return
        if not job.sent:
            self._unsent(job, StoppedError("the task was stopped"))
            return
        self._tell(job, level, ctx)

    def _placed(self, lane: Lane) -> _Worker | None:
        """The worker the policy gives a *lane* job, started now if a new one;
        None if it finds none with max_workers up. ValueError for one it names
        that has no room."""
        load = self.load()
        wid = self._policy.place(lane, load)
        if wid is None:
            full = len(load.shared) >= self._policy.max_workers
            return None if full else self._fleet.start()
        for w in load.shared:
            if w.id == wid and self._policy.has_room(w, lane):
                return self._fleet.workers[w.id]
        raise ValueError(
            f"policy placed a {lane.value} task on worker {wid}: it has no room"
        )

    def _send(self, job: _Job, w: _Worker) -> None:
        """Hand *job* to *w*, its worker; one that cannot be sent fails, and one
        whose Task was stopped meanwhile ends as stopped, never sent."""
        assert job.handle is not None  # set as its Task was made
        if not job.handle.begin():
            self._unsent(job, StoppedError("the task was stopped"))
            return
        try:
            w.send(job.lane, _sent(job))
        except Exception as e:
            self._unsent(job, e)
            return
        job.sent = True
        job.handle.accept()
        self._lg.trace(
            "task placed",
            extra={"task_id": job.task_id, "worker": w.id, "lane": job.lane.value},
        )

    def worker_ready(self, w: _Worker) -> None:
        """*w* is ready: send it the jobs it was given, in the order they came."""
        for jid in sorted(w.jobs):
            self._send(self.jobs[jid], w)

    def done(self, jid: int, result: Any, error: BaseException | None) -> None:
        """Take job *jid* off its worker and end its Task with the outcome."""
        job = self.jobs.get(jid)
        if job is None:
            return
        w = self._worker_of(job)
        if w is not None:
            w.release(job)
            if w.dedicated_job is not None:
                self._fleet.close(w)
            elif job.told:  # a stop that came after its end is kept there
                w.control.send((FORGET, jid), timeout=0)
            self._fleet.kill_if_only_lost(w)
        self._lg.trace(
            "task ended",
            extra={
                "task_id": job.task_id,
                "worker": job.worker,
                "error": type(error).__name__ if error else None,
            },
        )
        self.finish(job, result, error)

    def lost(self, jid: int) -> None:
        """Job *jid* was lost, and runs on in its worker, which is retired, and
        killed once its other jobs have ended."""
        job = self.jobs.get(jid)
        w = self._worker_of(job)
        if w is None or jid in w.lost:
            return
        w.lost.add(jid)
        assert job is not None  # it has a worker
        self._lg.warning(
            "task lost in its worker", extra={"task_id": job.task_id, "worker": w.id}
        )
        self._fleet.close(w)
        self._fleet.kill_if_only_lost(w)

    def _worker_of(self, job: _Job | None) -> _Worker | None:
        """The live worker *job* is placed on; None if it is none, or on none."""
        if job is None or job.worker is None:
            return None
        return self._fleet.workers.get(job.worker)

    def worker_ended(
        self, w: _Worker, error: BaseException, cause: BaseException | None
    ) -> None:
        """Fail with *error* the unfinished jobs of *w*, which ended with *cause*."""
        jobs = [self.jobs[jid] for jid in sorted(w.jobs)]
        count, task_ids = _first_task_ids(jobs)
        self._lg.trace(
            "worker ended",
            extra={"worker": w.id, "jobs": count, "task_ids": task_ids, "error": cause},
        )
        for job in jobs:
            self.finish(job, None, error)

    def _tell(self, job: _Job, level: int, ctx: TimeoutContext | None) -> None:
        """Tell *job*'s worker to cancel it as *ctx*, or at TOLD_KILL to kill
        it."""
        w = self._worker_of(job)
        if w is None or job.told >= level:
            return
        job.told = level
        if level == TOLD_KILL and w.dedicated_job is job:
            w.task.kill()
        elif level == TOLD_KILL:
            w.control.send((KILL, job.id), timeout=0)
        else:
            w.control.send((CANCEL, (job.id, ctx)), timeout=0)
        self._lg.trace(
            "task told to stop",
            extra={"task_id": job.task_id, "worker": w.id, "kill": level == TOLD_KILL},
        )

    def _unsent(self, job: _Job, error: BaseException) -> None:
        """End *job*, never sent to its worker, with *error*; a worker started
        for it alone is retired."""
        w = self._worker_of(job)
        if w is not None:
            w.release(job)
            if w.dedicated_job is not None:
                self._fleet.close(w)
        self.finish(job, None, error)

    def finish(self, job: _Job, result: Any, error: BaseException | None) -> None:
        """End *job*'s Task with its outcome; once: a later one is dropped."""
        self.jobs.pop(job.id, None)
        assert job.handle is not None  # set as its Task was made
        job.handle.settle(result, error)

    def fail_unsent(self, error: BaseException) -> None:
        """Fail with *error* the jobs whose workers are not ready."""
        for job in list(self.jobs.values()):
            if not job.sent:
                self._unsent(job, error)

    def fail_all(self, error: BaseException) -> None:
        """Fail with *error* every job not ended."""
        for job in list(self.jobs.values()):
            self.finish(job, None, error)


def _sent(job: _Job) -> Job:
    """*job* as its worker gets it."""
    assert job.task_id is not None  # set as its handle is made
    return Job(
        id=job.id,
        call=job.call,
        coroutine=job.coroutine,
        lg_suffix=job.lg_suffix,
        name=job.name,
        task_id=job.task_id,
        scope=job.scope,
    )


# The most task ids a log record names, next to the count of its jobs
_LOGGED_IDS = 20


def _first_task_ids(jobs: Iterable[_Job]) -> tuple[int, list[int]]:
    """How many *jobs* there are, and the ids of the Tasks of the first
    _LOGGED_IDS of them that have one, in the order given."""
    count, ids = 0, list[int]()
    for job in jobs:
        count += 1
        if job.task_id is not None and len(ids) < _LOGGED_IDS:
            ids.append(job.task_id)
    return count, ids
