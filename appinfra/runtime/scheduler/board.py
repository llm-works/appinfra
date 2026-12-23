# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's jobs: those waiting for a worker, by lane, and those a
worker has. A job is a task's call as the scheduler carries it: its lane, its
slot, the worker it is placed on, under an id of the scheduler's own."""

from __future__ import annotations

import contextlib
from collections import deque
from collections.abc import Iterable
from typing import Any

from ...log import Logger
from ..core.cancel.timeout import TimeoutContext
from ..errors import StoppedError
from .fleet import Fleet, _Worker
from .job import TOLD_KILL, _Job
from .policy import Lane, Load, Policy
from .worker import CANCEL, FORGET, KILL, Job


class _Queue:
    """The jobs of a lane no worker has, in the order they came: the nested
    ones, which alone take a slot given back, and the others."""

    def __init__(self) -> None:
        self._nested: deque[_Job] = deque()
        self._others: deque[_Job] = deque()

    def __len__(self) -> int:
        return len(self._nested) + len(self._others)

    def add(self, job: _Job) -> None:
        (self._nested if job.nested else self._others).append(job)

    def heads(self) -> list[_Job]:
        """The first job of each kind, the one spawned before first."""
        heads = [jobs[0] for jobs in (self._nested, self._others) if jobs]
        return sorted(heads, key=lambda job: job.id)

    def drop(self, job: _Job) -> None:
        """Take *job* out, if it is here."""
        with contextlib.suppress(ValueError):
            (self._nested if job.nested else self._others).remove(job)

    def clear(self) -> None:
        self._nested.clear()
        self._others.clear()


class Board:
    """The jobs of one Scheduler, by id in ``jobs`` until each has ended;
    changed on the dispatcher's task alone. It places them on the workers of
    its Fleet, and ends each one's Task with its outcome, once."""

    def __init__(self, lg: Logger, policy: Policy, fleet: Fleet) -> None:
        """Jobs placed per *policy* on the workers of *fleet*."""
        self._lg = lg
        self._policy = policy
        self._fleet = fleet
        self.queued = {lane: _Queue() for lane in Lane}
        self.jobs: dict[int, _Job] = {}

    def load(self, *, lent: bool = True) -> Load:
        """The jobs waiting and the live workers, as they are now; *lent* is
        as for _Worker.load()."""
        live = (w for w in self._fleet.workers.values() if not w.retiring)
        workers = tuple(w.load(lent=lent) for w in live)
        queued = {lane: len(queue) for lane, queue in self.queued.items()}
        return Load(Fleet.now(), queued, workers, self._fleet.late_in_a_row)

    def first_task_ids(self) -> tuple[int, list[int]]:
        """How many jobs it has, and the task ids of the first, as _first_task_ids()."""
        return _first_task_ids(self.jobs.values())

    def submit(self, job: _Job) -> None:
        """Queue *job*, or start an ISOLATED one's own worker."""
        assert job.handle is not None  # set as its Task was made
        if job.handle.stop.is_set():  # cancelled before this was read: never sent
            self.finish(job, None, StoppedError("the task was stopped"))
            return
        self.jobs[job.id] = job
        if not job.isolated:
            self.queued[job.lane].add(job)
        self._lg.trace(
            "task queued",
            extra={
                "task_id": job.task_id,
                "lane": job.lane.value,
                "isolated": job.isolated,
            },
        )
        if job.isolated:
            self._fleet.start(dedicated_job=job)

    def stop(self, jid: int, level: int, ctx: TimeoutContext | None) -> None:
        """Its Task was cancelled, as *ctx*, or killed: drop job *jid* if no
        worker has it, else tell its worker."""
        job = self.jobs.get(jid)
        if job is None:  # ended already
            return
        if job.worker is None:
            self._unsend(job)
            self.finish(job, None, StoppedError("the task was stopped"))
            return
        self._tell(job, level, ctx)

    def place(self) -> None:
        """Place the waiting jobs the policy finds a worker for."""
        for lane, queue in self.queued.items():
            while self._place_next(lane, queue):
                pass

    def _place_next(self, lane: Lane, queue: _Queue) -> bool:
        """Place the first job of *queue* the policy finds a worker for; False
        if there is none."""
        for job in queue.heads():
            # A slot given back is for what its job may wait for: else each
            # job queued would start, and wait, before one went on
            wid = self._policy.place(lane, self.load(lent=job.nested))
            if wid is not None:
                w = self._placed(wid, lane, job.nested)
                queue.drop(job)
                self._send(job, w)
                return True
        return False

    def _placed(self, wid: int, lane: Lane, lent: bool) -> _Worker:
        """Worker *wid*; ValueError unless it is live with a free *lane* slot,
        one given back included if *lent*."""
        w = self._fleet.workers.get(wid)
        if w is None or w.retiring or w.load(lent=lent).free(lane) <= 0:
            raise ValueError(
                f"policy placed a job on worker {wid}: no free {lane.value} slot"
            )
        return w

    def _send(self, job: _Job, w: _Worker) -> None:
        """Hand *job* to *w*; one that cannot be sent fails, and one whose Task
        was stopped meanwhile ends as stopped, never sent."""
        assert job.handle is not None  # set as its Task was made
        if not job.handle.begin():
            self.finish(job, None, StoppedError("the task was stopped"))
            return
        try:
            w.send(job.lane, _sent(job))
        except TimeoutError:  # A full async lane; a sync job is never refused
            raise
        except Exception as e:
            self.finish(job, None, e)
            return
        job.worker = w.id
        w.take(job)
        assert job.handle is not None  # set as its Task was made
        job.handle.accept()
        self._lg.trace(
            "task placed",
            extra={"task_id": job.task_id, "worker": w.id, "lane": job.lane.value},
        )

    def worker_ready(self, w: _Worker) -> None:
        """*w* is ready: a dedicated one gets its job, or is closed."""
        job = w.dedicated_job
        if job is None:
            return
        if job.id in self.jobs:
            self._send(job, w)
        if job.id not in self.jobs:
            self._fleet.close(w)

    def done(self, jid: int, result: Any, error: BaseException | None) -> None:
        """Free job *jid*'s slot and end its Task with the outcome."""
        job = self.jobs.get(jid)
        if job is None:
            return
        workers = self._fleet.workers
        w = workers.get(job.worker) if job.worker is not None else None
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

    def waits(self, jid: int, waits: bool) -> None:
        """Job *jid* waits for a task it spawned, or one in a Scope it made, its
        slot free meanwhile, or no longer does: it has a slot again, if one too
        many for its worker."""
        job = self.jobs.get(jid)
        w = self._worker_of(job)
        if w is None or waits is (jid in w.waiting):
            return
        assert job is not None  # it has a worker
        if waits:
            w.lend(job)
        else:
            w.take(job)

    def lost(self, jid: int) -> None:
        """Job *jid* was lost, and runs on in its worker: it keeps its slot,
        and the worker is retired, and killed once its other jobs have ended."""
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
        # A dedicated worker's job, not sent yet if it died before ready
        dedicated = w.dedicated_job
        ended = w.jobs if dedicated is None else w.jobs | {dedicated.id}
        count, task_ids = _first_task_ids(
            self.jobs[j] for j in sorted(ended) if j in self.jobs
        )
        self._lg.trace(
            "worker ended",
            extra={"worker": w.id, "jobs": count, "task_ids": task_ids, "error": cause},
        )
        for jid in list(ended):
            job = self.jobs.get(jid)
            if job is not None:
                self.finish(job, None, error)

    def _tell(self, job: _Job, level: int, ctx: TimeoutContext | None) -> None:
        """Tell *job*'s worker to cancel it as *ctx*, or at TOLD_KILL to kill
        it."""
        assert job.worker is not None  # stop() drops a job no worker has
        w = self._fleet.workers.get(job.worker)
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

    def _unsend(self, job: _Job) -> None:
        """Drop *job*, which no worker has, and retire a worker started for it."""
        if job.isolated:
            for each in list(self._fleet.workers.values()):
                if each.dedicated_job is job:
                    self._fleet.close(each)
        self.queued[job.lane].drop(job)
        self.jobs.pop(job.id, None)

    def finish(self, job: _Job, result: Any, error: BaseException | None) -> None:
        """End *job*'s Task with its outcome; once: a later one is dropped."""
        self.jobs.pop(job.id, None)
        assert job.handle is not None  # set as its Task was made
        job.handle.settle(result, error)

    def fail_unplaced(self, error: BaseException) -> None:
        """Fail with *error* the jobs no worker has; none waits any more."""
        for job in list(self.jobs.values()):
            if job.worker is None:
                self.finish(job, None, error)
        for queue in self.queued.values():
            queue.clear()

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
