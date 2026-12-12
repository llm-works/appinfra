# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Scheduler's task runs: the one owner of its jobs and workers.

Everything reaches it as an event on one Chan, handled in the order sent: a
job submitted or stopped by its Task, a worker ready, a job's end, a worker's
own. Inside, a job is a task's call as the scheduler carries it: its lane,
its slot, the worker it is placed on, under an id of the scheduler's own."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from ...log import Logger
from ..chan import Chan, ClosedError
from ..core.child import Asker
from ..core.loop import was_killed
from ..core.task import SpawnsFor, Target, Task, TaskDone, this_task
from ..core.uninterrupted import uninterrupted
from ..errors import (
    NotRunningError,
    StoppedError,
    TaskLostError,
    WorkerNotReadyError,
)
from ..stop import StopSignal
from .job import STOP, STOPPED, STOPS, SUBMIT, TOLD_KILL, _Job
from .policy import Lane, Load, Policy, WorkerLoad
from .worker import (
    CANCEL,
    CLOSE,
    DONE,
    FORGET,
    JOB,
    KILL,
    LOST,
    READY,
    WAITS,
    Control,
    Job,
)

# Shared workers in a row that end before they are ready, none ready between,
# at which the scheduler stops: whatever kills them is not going away, and the
# jobs waiting would wait for good while one worker after another starts. A
# dedicated worker is not counted: its death fails its own job, none waits on it
_UNSTARTED_LIMIT = 3

# Seconds the serving loop waits at least for its policy's next check: a wait
# of 0 would not await, and a policy answering 0 again and again would hold
# the loop from every other task on it
_MIN_CHECK = 0.001

# Events of the dispatcher to its own task, from any thread
_KILL_WORKERS = "kill-workers"  # (_KILL_WORKERS,): its task was lost, by a kill
_WAKE = "wake"  # (_WAKE,): a worker's Task has ended, while its events are not read


def _now() -> float:
    """The dispatcher's clock: ready deadlines, idleness and the load's time."""
    return time.monotonic()


def _soonest(waits: Iterable[float | None]) -> float | None:
    """The shortest of *waits*, _MIN_CHECK at least; None if there is none."""
    # One a thread's receive refuses (OverflowError), infinite or past
    # TIMEOUT_MAX, is none
    due = [w for w in waits if w is not None and w < threading.TIMEOUT_MAX]
    return max(min(due), _MIN_CHECK) if due else None


class _WorkersNeverReadyError(Exception):
    """Ends the serving task: workers keep ending before they are ready."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"{_UNSTARTED_LIMIT} workers ended before they were ready")
        self.cause = cause  # what ended the last of them


class _RuntimeClosingError(Exception):
    """The scheduler's runtime refused a worker: it is shutting down, a stop."""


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


class _Worker:
    """A worker process as the dispatcher holds it."""

    def __init__(
        self,
        wid: int,
        task: Task,
        async_lane: Chan[Job],
        control: Chan[Control],
        slots: dict[Lane, int],
        dedicated_job: _Job | None,
    ) -> None:
        self.id = wid
        self.task = task
        self.async_lane = async_lane
        self.control = control
        self.slots = slots
        # The target=Target.ISOLATED job it was started for, which alone runs on it
        self.dedicated_job = dedicated_job
        self.running = dict.fromkeys(Lane, 0)  # the slots taken
        self.lent = dict.fromkeys(Lane, 0)  # those given back by jobs that wait
        # Its jobs that are not nested, those that wait included
        self.outside = dict.fromkeys(Lane, 0)
        self.jobs: set[int] = set()
        # Those of its jobs that wait for a job they spawned: they take no slot
        self.waiting: set[int] = set()
        # Those of its jobs that were lost and run on: they keep their slots
        self.lost: set[int] = set()
        self.ready = False
        self.retiring = False
        self.idle_since: float | None = None
        self.started_at = _now()  # its ready deadline counts from here
        self.late_error: WorkerNotReadyError | None = None  # once killed as late

    def load(self, *, lent: bool = True) -> WorkerLoad:
        """Its load; unless *lent*, a slot given back by a job that is not
        nested counts as taken, so that those never outnumber the slots."""
        running = dict(self.running)
        if not lent:
            running = {n: max(taken, self.outside[n]) for n, taken in running.items()}
        return WorkerLoad(
            self.id,
            self.ready,
            dict(self.slots),
            running,
            dict(self.lent),
            self.idle_since,
            dedicated=self.dedicated_job is not None,
        )

    def send(self, lane: Lane, job: Job) -> None:
        """Hand *job* over without waiting: a sync one on the control Chan,
        an async one on the lane. Only the lane is bounded by the worker's
        slots: the sync slots are the dispatcher's to check (_placed())."""
        if lane is Lane.SYNC:
            self.control.send((JOB, job), timeout=0)
        else:
            self.async_lane.send(job, timeout=0)

    def take(self, job: _Job) -> None:
        """*job* takes a slot: it was sent, or waits no longer."""
        if job.id in self.waiting:
            self.waiting.discard(job.id)
            self.lent[job.lane] -= 1
        elif job.id not in self.jobs:
            self.jobs.add(job.id)
            self.outside[job.lane] += not job.nested
        self.running[job.lane] += 1
        self.idle_since = None

    def lend(self, job: _Job) -> None:
        """*job*, which waits, needs no slot for now."""
        self.waiting.add(job.id)
        self.lent[job.lane] += 1
        self.running[job.lane] -= 1

    def release(self, job: _Job) -> None:
        """*job* has ended: its slot is free, if it had not given it back."""
        if job.id in self.waiting:
            self.waiting.discard(job.id)
            self.lent[job.lane] -= 1
        else:
            self.running[job.lane] -= 1
        self.outside[job.lane] -= not job.nested
        self.jobs.discard(job.id)
        self.lost.discard(job.id)
        if not self.jobs:
            self.idle_since = _now()

    def close(self) -> None:
        """Send it no more jobs: it ends the jobs it has, then exits."""
        self.async_lane.close()
        self.control.send((CLOSE, None), timeout=0)


def _unwatched(_: Load) -> None:
    """Dispatcher's on_load, when nothing follows its load."""


def _unheard() -> None:
    """Dispatcher's on_down, when nothing is told it shut down."""


class Dispatcher:
    """A Scheduler's jobs and workers, changed by its task alone.

    run() or run_on_thread() is that task's call, for a task on the loop or
    on a thread. ended() or ended_on_thread() is to be registered on that
    task's _on_end(), and returned() on its _when_returned(): between them,
    every job ends, whenever the task ends. From any thread: ``snapshot``,
    the load it saw last, and ``down``."""

    # Its task's own stop, set as run() begins: read on that task alone
    _stop: StopSignal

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
        on_load: Callable[[Load], None] = _unwatched,
        on_down: Callable[[], None] = _unheard,
    ) -> None:
        """Serve *events* on *rt* per *policy*. Each worker process runs
        *worker*, and what a job there spawns goes to *spawner*. On its task,
        *on_load* gets each load whose waiting tasks or workers changed, and
        *on_down* is called once it shuts down, before it fails a job for
        that; neither may block or raise."""
        self._lg = lg
        self._runtime = rt
        self._policy = policy
        self._name = name
        # SUBMIT and STOP from a job's Task; READY, DONE and each worker's
        # own TaskDone from the workers
        self._events = events
        self._spawner = spawner
        self._worker = worker
        self._worker_ids = itertools.count(1)
        self._queued = {lane: _Queue() for lane in Lane}
        self._jobs: dict[int, _Job] = {}
        self._workers: dict[int, _Worker] = {}
        self._by_task: dict[int, int] = {}  # a worker's task id: its worker id
        self._unstarted = 0  # workers in a row that ended before ready
        self._late_in_a_row = 0  # shared workers killed as late: Load.late
        # What it shut down with, None until then (down): what a job ends
        # with that its stop ended
        self._down_error: BaseException | None = None
        self._drained = False  # shut down, and every worker has ended
        self._gone_run = False  # _gone() has ended the jobs left
        # What it failed with, not a stop: run() raises it once drained
        self._failure: BaseException | None = None
        self._snapshot = Load(_now(), dict.fromkeys(Lane, 0), (), 0)
        self._on_load = on_load
        self._on_down = on_down

    @property
    def snapshot(self) -> Load:
        """The load its task saw last."""
        return self._snapshot

    def _publish(self, load: Load) -> None:
        """Make *load* the snapshot, telling on_load if it changed."""
        seen, self._snapshot = self._snapshot, load
        if (load.queued, load.workers) != (seen.queued, seen.workers):
            self._on_load(load)

    @property
    def down(self) -> bool:
        """True once it shut down: nothing is placed any more."""
        return self._down_error is not None

    # Its stop reaches it as StoppedError from its wait for an event: a
    # cancel would end it at an await of its shutdown
    @uninterrupted
    async def run(self) -> None:
        """Handle the events until stopped, then shut down and drain. Raises
        what it failed with, once drained: its jobs end with the same."""
        stop = self._stop = this_task().stop
        try:
            with self._failing():
                self._dispatch()
                while not self.down:
                    wait = self._next_wait()  # a policy's error is a failure
                    try:
                        event = await self._events.arecv(timeout=wait, stop=stop)
                    except TimeoutError:  # The policy's next check is due
                        event = None
                    except StoppedError:  # This task stopped
                        break
                    self._turn(event, stop)
        finally:
            self._shut_down(StoppedError(STOPPED))
            await self._until_drained()
        if self._failure is not None:
            raise self._failure

    def run_on_thread(self) -> None:
        """run(), for a task on a thread: it blocks where run() awaits."""
        stop = self._stop = this_task().stop
        try:
            with self._failing():
                self._dispatch()
                while not self.down:
                    wait = self._next_wait()
                    try:
                        event = self._events.recv(timeout=wait, stop=stop)
                    except TimeoutError:
                        event = None
                    except StoppedError:
                        break
                    self._turn(event, stop)
        finally:
            self._shut_down(StoppedError(STOPPED))
            self._drain_on_thread()
        if self._failure is not None:
            raise self._failure

    def ended(self, done: TaskDone) -> None:
        """The task has ended, on any thread: what is left of it goes. Not if
        it was lost: its drain may still run on the loop, and settles the jobs
        as it ends; under shutdown() the jobs' Tasks are lost with it."""
        if not isinstance(done.error, TaskLostError):
            self._gone()

    def ended_on_thread(self, done: TaskDone) -> None:
        """ended(), for a task on a thread: lost, its call runs on, is told
        to kill its workers, and settles the jobs as its drain ends."""
        if not isinstance(done.error, TaskLostError):
            self._gone()
            return
        # A thread's kill loses it, and does nothing else to it: its call,
        # which alone may touch the workers, hears of it as an event
        with contextlib.suppress(ClosedError):
            self._events.send((_KILL_WORKERS,), timeout=0)

    def returned(self) -> None:
        """The task's call has ended, or will never run: to be registered on
        that task's _when_returned(). A call stopped before its first step, then
        lost, never settled the jobs, nor did ended(): this does."""
        if not self._gone_run:
            self._gone()

    def _next_wait(self) -> float | None:
        """Seconds until the policy's next check or a worker's ready deadline,
        whichever comes first; None if there is neither."""
        return _soonest([self._policy.next_check(self._loaded()), *self._ready_waits()])

    def _ready_waits(self) -> list[float]:
        """Seconds until each starting worker's ready deadline."""
        now = _now()
        return [self._deadline(w) - now for w in self._unready()]

    def _soonest_ready(self) -> float | None:
        """Seconds until the first ready deadline, for a drain; None if none."""
        return _soonest(self._ready_waits())

    def _turn(self, event: Any, stop: StopSignal) -> None:
        """Handle *event*, None if a check came due instead; one that comes
        with *stop* set hands out no job."""
        if event is not None:
            self._handle(event, stop)
        self._kill_late(lambda queued: self._handle(queued, stop), draining=False)
        self._retire()
        self._publish(self._loaded())

    def _handle(self, event: Any, stop: StopSignal) -> None:
        """Handle *event*; one that comes with *stop* set hands out no job."""
        if stop.is_set():
            self._shut_down(StoppedError(STOPPED))
        self._on(event)

    def _unready(self) -> list[_Worker]:
        """The workers starting that a ready deadline still applies to: one
        retired before it was ready too, which may hang in its start."""
        return [
            w for w in self._workers.values() if not w.ready and w.late_error is None
        ]

    def _deadline(self, w: _Worker) -> float:
        """When *w* must be ready by, on _now()'s clock."""
        return w.started_at + self._policy.ready_timeout

    def _late(self) -> list[_Worker]:
        """The workers starting that are past their ready deadline."""
        now = _now()
        return [w for w in self._unready() if now >= self._deadline(w)]

    def _kill_late(self, handle: Callable[[Any], None], *, draining: bool) -> None:
        """Kill each worker past its ready deadline, the events queued handled
        first with *handle*: its end fails its jobs with the deadline's error,
        and is counted as _count_unready() says. Serving, not once shut down:
        the drain then does it, *draining*."""
        late = self._late()
        if not late:
            return
        # A READY queued meanwhile came in time: the events already queued are
        # handled first, only those, so that a steady flow cannot hold it off
        for _ in range(len(self._events)):
            try:
                event = self._events.recv(timeout=0)
            except (ClosedError, TimeoutError):
                break
            handle(event)
        if draining or not self.down:
            # Only those late before: one late since may have a READY queued
            # meanwhile, which the next turn hears first
            unready = self._unready()
            self._kill_overdue([w for w in late if w in unready])

    def _kill_overdue(self, late: list[_Worker]) -> None:
        """Kill each worker of *late*, past its ready deadline."""
        for w in late:
            timeout = self._policy.ready_timeout
            w.late_error = WorkerNotReadyError(
                f"worker {w.id} was not ready within {timeout} s"
            )
            self._lg.warning("worker not ready in time", extra={"worker": w.id})
            w.task.kill()

    @contextlib.contextmanager
    def _failing(self) -> Iterator[None]:
        """What ends the serving: each failure shuts the scheduler down."""
        try:
            yield
        except _WorkersNeverReadyError as e:
            self._fail(e.cause, str(e))
        except _RuntimeClosingError:
            # A worker wanted as the runtime shuts down, this task not
            # stopped yet: the stop, which the serving carries out
            pass
        except Exception as e:  # The scheduler cannot go on: its jobs fail with it
            self._fail(e, "scheduler failed")

    async def _until_drained(self) -> None:
        """Wait, through any cancel, until every worker has ended (_drain())."""
        loop = asyncio.get_running_loop()
        # Its kill may have come as the cancel that ended its loop, or comes
        # as one while it waits here
        self._kill_if_killed()
        # A drain cancelled before its first step never ran: start it again
        while not self._drained:
            draining = loop.create_task(self._drain())
            await _until_ended(draining, self._kill_if_killed)

    def _kill_if_killed(self) -> None:
        """Hard-stop every worker if this task, on the loop, was."""
        if was_killed():
            self._kill_workers()

    async def _drain(self) -> None:
        """Handle the workers' events once shut down, until every worker has
        ended; one hung in its start is killed at its ready deadline."""
        try:
            while self._workers:
                try:
                    event = await self._events.arecv(timeout=self._soonest_ready())
                except asyncio.CancelledError:
                    continue
                except TimeoutError:  # No event meanwhile, a READY neither
                    self._kill_overdue(self._late())
                    continue
                self._on(event)
                self._kill_late(self._on, draining=True)  # through a steady flow too
                self._publish(self._loaded())
        except Exception as e:
            self._drain_failed(e)
            # Its events are no longer to be trusted: their Tasks' ends are
            await self._until_workers_ended()
        finally:
            self._drain_ended()

    def _drain_on_thread(self) -> None:
        """_drain(), for run_on_thread(): its kill comes as an event."""
        try:
            while self._workers:
                try:
                    event = self._events.recv(timeout=self._soonest_ready())
                except TimeoutError:  # No event meanwhile, a READY neither
                    self._kill_overdue(self._late())
                    continue
                self._on(event)
                self._kill_late(self._on, draining=True)  # through a steady flow too
                self._publish(self._loaded())
        except Exception as e:
            self._drain_failed(e)
            self._until_workers_ended_on_thread()
        finally:
            self._drain_ended()

    def _drain_failed(self, error: Exception) -> None:
        """Log *error*: what the scheduler failed with, if nothing before it."""
        self._lg.warning(
            "scheduler drain failed",
            extra={"exception": error, "task_ids": _task_ids(self._jobs.values())},
        )
        self._failure = self._failure or error

    def _drain_ended(self) -> None:
        self._gone()
        self._publish(self._loaded())
        self._drained = True

    async def _until_workers_ended(self) -> None:
        """Wait, through any cancel, until each worker's Task has ended."""
        self._kill_unready()
        for w in list(self._workers.values()):
            while True:
                try:
                    await w.task.ajoin()
                    break
                except asyncio.CancelledError:
                    continue

    def _until_workers_ended_on_thread(self) -> None:
        """_until_workers_ended(), for run_on_thread(): its kill still comes
        as an event, and each worker's end as one after its Task has ended."""
        self._kill_unready()
        workers = list(self._workers.values())
        for w in workers:
            w.task._on_end(self._wake)
        with contextlib.suppress(ClosedError):
            while any(w.task.alive() for w in workers):
                if self._events.recv() == (_KILL_WORKERS,):
                    self._kill_workers()

    def _kill_unready(self) -> None:
        """Kill each worker not ready: with the events no longer trusted, one
        cannot be heard getting ready, and it runs no job yet."""
        for w in self._unready():
            w.task.kill()

    def _wake(self, _: TaskDone) -> None:
        """End a wait for an event, from any thread: there is something to see."""
        with contextlib.suppress(ClosedError):
            self._events.send((_WAKE,), timeout=0)

    def _kill_workers(self) -> None:
        """Hard-stop every worker still running: the scheduler's kill is theirs."""
        for w in list(self._workers.values()):
            if w.task.alive():
                w.task.kill()

    def _gone(self) -> None:
        """The task ends, or has: no event is read any more, and a job not
        ended ends as stopped, or with what the scheduler failed with, one
        never taken included."""
        self._gone_run = True
        # A failure while draining came after the shutdown's error was set
        error = self._failure or self._down_error or StoppedError(STOPPED)
        self._events.close()
        while True:
            try:
                event = self._events.recv(timeout=0)
            except (ClosedError, TimeoutError):
                break
            if not isinstance(event, TaskDone) and event[0] == SUBMIT:
                self._finish(event[1], None, error)
        for job in list(self._jobs.values()):
            self._finish(job, None, error)

    def _on(self, event: Any) -> None:
        """Handle an event: a worker ready, a job's end or a worker's own; a
        job submitted or stopped by its Task."""
        if isinstance(event, TaskDone):
            self._worker_ended(event)
        elif event[0] == READY:
            self._worker_ready(event[1])
        elif event[0] == DONE:
            _, jid, result, error = event
            self._job_done(jid, result, error)
        elif event[0] == LOST:
            self._job_lost(event[1])
        elif event[0] == WAITS:
            self._job_waits(event[1], event[2])
        elif event[0] == SUBMIT:
            self._submit(event[1])
        elif event[0] == STOP:
            self._stop_job(event[1], event[2])
        elif event[0] == _KILL_WORKERS:
            self._kill_workers()
        if not self.down:
            self._dispatch()

    def _submit(self, job: _Job) -> None:
        """Queue *job*, or start an ISOLATED one's own worker."""
        if self.down or self._stop.is_set():
            # What the others no worker had ended with: a failure's error too
            self._finish(job, None, self._down_error or StoppedError(STOPPED))
            return
        assert job.handle is not None  # set as its Task was made
        if job.handle.stop.is_set():  # cancelled before this was read: never sent
            self._finish(job, None, StoppedError("the task was stopped"))
            return
        self._jobs[job.id] = job
        if not job.isolated:
            self._queued[job.lane].add(job)
        self._lg.trace(
            "task queued",
            extra={
                "task_id": job.task_id,
                "lane": job.lane.value,
                "isolated": job.isolated,
            },
        )
        if job.isolated:
            self._start_worker(dedicated_job=job)

    def _stop_job(self, jid: int, level: int) -> None:
        """Its Task was cancelled, or killed: drop job *jid* if no worker has
        it, else tell its worker."""
        job = self._jobs.get(jid)
        if job is None:  # ended already
            return
        if job.worker is None:
            self._unsend(job)
            self._finish(job, None, StoppedError("the task was stopped"))
            return
        self._tell(job, level)

    def _dispatch(self) -> None:
        """Start workers, then place the waiting jobs the policy finds one for."""
        # Workers first: place() then sees the ones coming up for the waiting
        for _ in range(self._policy.start(self._loaded())):
            self._start_worker()
        for lane, queue in self._queued.items():
            while self._place_next(lane, queue):
                pass
        self._publish(self._loaded())

    def _place_next(self, lane: Lane, queue: _Queue) -> bool:
        """Place the first job of *queue* the policy finds a worker for; False
        if there is none."""
        for job in queue.heads():
            # A slot given back is for what its job may wait for: else each
            # job queued would start, and wait, before one went on
            wid = self._policy.place(lane, self._loaded(lent=job.nested))
            if wid is not None:
                w = self._placed(wid, lane, job.nested)
                queue.drop(job)
                self._send(job, w)
                return True
        return False

    def _placed(self, wid: int, lane: Lane, lent: bool) -> _Worker:
        """Worker *wid*; ValueError unless it is live with a free *lane* slot,
        one given back included if *lent*."""
        w = self._workers.get(wid)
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
            self._finish(job, None, StoppedError("the task was stopped"))
            return
        try:
            w.send(job.lane, _sent(job))
        except TimeoutError:  # A full async lane; a sync job is never refused
            raise
        except Exception as e:
            self._finish(job, None, e)
            return
        job.worker = w.id
        w.take(job)
        assert job.handle is not None  # set as its Task was made
        job.handle.accept()
        self._lg.trace(
            "task placed",
            extra={"task_id": job.task_id, "worker": w.id, "lane": job.lane.value},
        )

    def _start_worker(self, dedicated_job: _Job | None = None) -> None:
        """Start a worker with the policy's slots, or one slot for *dedicated_job*."""
        wid = next(self._worker_ids)
        if dedicated_job is None:
            slots = self._policy.slots()
        else:
            slots = {lane: int(lane == dedicated_job.lane) for lane in Lane}
        async_lane: Chan[Job] = Chan(slots[Lane.ASYNC])
        control: Chan[Control] = Chan(None)
        task = self._spawn_worker(wid, async_lane, control, slots[Lane.ASYNC])
        self._workers[wid] = _Worker(
            wid, task, async_lane, control, slots, dedicated_job
        )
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

    def _spawn_worker(
        self,
        wid: int,
        async_lane: Chan[Job],
        control: Chan[Control],
        async_slots: int,
    ) -> Task:
        """Spawn worker *wid*'s process task on the scheduler's runtime."""
        # The scheduler is its spawner: what a job there spawns with a target
        # other than LOCAL is a job of the scheduler. Only jobs run there
        events = self._events
        args = (wid, async_lane, control, events, async_slots)
        name, lg = f"{self._name}-worker-{wid}", f"worker-{wid}"
        try:
            return self._runtime._spawn_for(
                self._spawner, self._worker, args, name, events, Target.ISOLATED, lg
            )
        except NotRunningError as e:  # only this refusal is the runtime shutting down
            raise _RuntimeClosingError from e

    def _worker_ready(self, wid: int) -> None:
        """Mark worker *wid* ready; a dedicated one gets its job, or is closed."""
        w = self._workers.get(wid)
        if w is None or w.late_error is not None:  # killed as late: it ends instead
            return
        w.ready, w.idle_since = True, _now()
        self._lg.trace("worker ready", extra={"worker": w.id})
        job = w.dedicated_job
        if job is None:
            self._unstarted = self._late_in_a_row = 0
            return
        if job.id in self._jobs:
            self._send(job, w)
        if job.id not in self._jobs:
            self._close(w)

    def _job_done(self, jid: int, result: Any, error: BaseException | None) -> None:
        """Free job *jid*'s slot and end its Task with the outcome."""
        job = self._jobs.get(jid)
        if job is None:
            return
        if self._down_error is not None and isinstance(error, STOPS):
            error = self._down_error
        w = self._workers.get(job.worker) if job.worker is not None else None
        if w is not None:
            w.release(job)
            if w.dedicated_job is not None:
                self._close(w)
            elif job.told:  # a stop that came after its end is kept there
                w.control.send((FORGET, jid), timeout=0)
            self._kill_if_only_lost(w)
        self._lg.trace(
            "task ended",
            extra={
                "task_id": job.task_id,
                "worker": job.worker,
                "error": type(error).__name__ if error else None,
            },
        )
        self._finish(job, result, error)

    def _job_waits(self, jid: int, waits: bool) -> None:
        """Job *jid* waits for a job it spawned, its slot free meanwhile, or
        no longer does: it has a slot again, if one too many for its worker."""
        job = self._jobs.get(jid)
        w = None if job is None or job.worker is None else self._workers.get(job.worker)
        if w is None or waits is (jid in w.waiting):
            return
        assert job is not None  # it has a worker
        if waits:
            w.lend(job)
        else:
            w.take(job)

    def _job_lost(self, jid: int) -> None:
        """Job *jid* was lost, and runs on in its worker: it keeps its slot,
        and the worker is retired, and killed once its other jobs have ended."""
        job = self._jobs.get(jid)
        w = None if job is None or job.worker is None else self._workers.get(job.worker)
        if w is None or jid in w.lost:
            return
        w.lost.add(jid)
        assert job is not None  # it has a worker
        self._lg.warning(
            "task lost in its worker", extra={"task_id": job.task_id, "worker": w.id}
        )
        self._close(w)
        self._kill_if_only_lost(w)

    def _kill_if_only_lost(self, w: _Worker) -> None:
        """Kill *w* if lost jobs are all it still runs: nothing else ends them."""
        if w.lost and w.jobs <= w.lost:
            w.task.kill()

    def _worker_ended(self, end: TaskDone) -> None:
        """Fail the ended worker's unfinished jobs, and count it if it ended
        before it was ready (_count_unready)."""
        wid = self._by_task.pop(end.task_id, None)
        w = self._workers.pop(wid, None) if wid is not None else None
        if w is None:
            return
        error = w.late_error or end.error or RuntimeError(f"worker {wid} exited")
        if self._down_error is not None:
            error = self._down_error
        self._lg.trace(
            "worker ended",
            extra={
                "worker": wid,
                "task_ids": _task_ids(self._jobs[j] for j in w.jobs if j in self._jobs),
                "error": end.error,
            },
        )
        # A dedicated worker's job, not sent yet if it died before ready
        dedicated = w.dedicated_job
        ended = w.jobs if dedicated is None else w.jobs | {dedicated.id}
        for jid in list(ended):
            job = self._jobs.get(jid)
            if job is not None:
                self._finish(job, None, error)
        if not self.down:  # else stopped before it was ready: not one that cannot start
            self._count_unready(w, dedicated is not None, error)

    def _count_unready(self, w: _Worker, dedicated: bool, error: BaseException) -> None:
        """Count *w*, ended before it was ready, toward _UNSTARTED_LIMIT; a late
        one only while no shared worker is ready, and toward Load.late."""
        if w.late_error is not None and not dedicated:
            self._late_in_a_row += 1
        if w.late_error is not None and self._serving():
            return  # slow to start, beside one that did: it is replaced
        if not dedicated and not w.ready and not w.retiring:
            self._unstarted += 1
            if self._unstarted >= _UNSTARTED_LIMIT:
                raise _WorkersNeverReadyError(error)

    def _serving(self) -> bool:
        """True if a shared worker is ready and not retiring."""
        return any(
            w.ready and not w.retiring and w.dedicated_job is None
            for w in self._workers.values()
        )

    def _retire(self) -> None:
        """Close the shared workers the policy retires."""
        for wid in self._policy.retire(self._loaded()):
            w = self._workers.get(wid)
            if w is not None and w.dedicated_job is None:
                self._close(w)

    def _close(self, w: _Worker) -> None:
        """Retire *w*, once: it drains what it was sent, then exits."""
        if w.retiring:
            return
        w.retiring = True
        self._lg.trace("worker retired", extra={"worker": w.id})
        w.close()

    def _tell(self, job: _Job, level: int) -> None:
        """Tell *job*'s worker to stop it, or at TOLD_KILL to kill it."""
        assert job.worker is not None  # _stop_job() drops a job no worker has
        w = self._workers.get(job.worker)
        if w is None or job.told >= level:
            return
        job.told = level
        if level == TOLD_KILL and w.dedicated_job is job:
            w.task.kill()
        else:
            kind = KILL if level == TOLD_KILL else CANCEL
            w.control.send((kind, job.id), timeout=0)
        self._lg.trace(
            "task told to stop",
            extra={"task_id": job.task_id, "worker": w.id, "kill": level == TOLD_KILL},
        )

    def _unsend(self, job: _Job) -> None:
        """Drop *job*, which no worker has, and retire a worker started for it."""
        if job.isolated:
            for each in list(self._workers.values()):
                if each.dedicated_job is job:
                    self._close(each)
        self._queued[job.lane].drop(job)
        self._jobs.pop(job.id, None)

    def _finish(self, job: _Job, result: Any, error: BaseException | None) -> None:
        """End *job*'s Task with its outcome; once: a later one is dropped."""
        self._jobs.pop(job.id, None)
        assert job.handle is not None  # set as its Task was made
        job.handle.settle(result, error)

    def _fail(self, error: BaseException, message: str) -> None:
        """Log *error* and shut down with it, unless shut down already."""
        if self.down:
            return
        self._lg.warning(message, extra={"exception": error})
        self._failure = error
        self._shut_down(error)

    def _shut_down(self, error: BaseException) -> None:
        """Once: tell every worker to stop; fail with *error* jobs no worker has."""
        if self.down:
            return
        self._down_error = error
        self._on_down()
        for job in list(self._jobs.values()):
            if job.worker is None:
                self._finish(job, None, error)
        for queue in self._queued.values():
            queue.clear()
        for w in self._workers.values():
            w.task.cancel()
        self._publish(self._loaded())

    def _loaded(self, *, lent: bool = True) -> Load:
        """The jobs waiting and the live workers, as they are now; *lent* is
        as for _Worker.load()."""
        live = (w for w in self._workers.values() if not w.retiring)
        workers = tuple(w.load(lent=lent) for w in live)
        queued = {lane: len(queue) for lane, queue in self._queued.items()}
        return Load(_now(), queued, workers, self._late_in_a_row)


async def _until_ended(
    future: asyncio.Future[Any], on_cancel: Callable[[], None]
) -> None:
    """Await until *future* is done, through any cancel of the awaiting task,
    calling *on_cancel* for each."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            on_cancel()


def _sent(job: _Job) -> Job:
    """*job* as its worker gets it."""
    asker = None
    if job.scope is not None:
        assert job.task_id is not None  # set as its handle is made
        asker = Asker(job.task_id, job.scope.name)
    return Job(
        id=job.id,
        call=job.call,
        coroutine=job.coroutine,
        lg_suffix=job.lg_suffix,
        name=job.name,
        asker=asker,
    )


def _task_ids(jobs: Iterable[_Job]) -> list[int]:
    """The ids of the Tasks of *jobs*, as the logs name them."""
    return sorted(j.task_id for j in jobs if j.task_id is not None)
