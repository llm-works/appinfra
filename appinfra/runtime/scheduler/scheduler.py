# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: runs jobs in worker processes, coordinated on the runtime's loop."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import itertools
import pickle
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from ...log import Logger, LoggerFactory
from ..chan import Chan, ClosedError
from ..chan.chan import _copied
from ..core.args import _lg_suffix, _task_target
from ..core.loop import was_killed
from ..core.runtime import Runtime
from ..core.task import Spawner, Target, Task, TaskDone, _running, this_task
from ..core.uninterrupted import uninterrupted
from ..errors import NoSlotError, NotRunningError, StoppedError
from ..stop import StopSignal
from .hooks import DEFAULT_HOOKS, Hooks
from .policy import DEFAULT_POLICY, Lane, Load, Policy
from .worker import (
    CANCEL,
    DONE,
    KILL,
    LOST,
    READY,
    TOLD_CANCEL,
    TOLD_KILL,
    Control,
    Job,
    _Job,
    _Worker,
    work,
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

# What a cancelled job ends with when its stop itself ended it: neither a
# result nor an error of its own
_STOPS = (asyncio.CancelledError, StoppedError)


class _WorkersNeverReadyError(Exception):
    """Ends the serving task: workers keep ending before they are ready."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"{_UNSTARTED_LIMIT} workers ended before they were ready")
        self.cause = cause  # what ended the last of them


class _RuntimeClosingError(Exception):
    """The scheduler's runtime refused a worker: it is shutting down, a stop."""


class Scheduler:
    """Runs jobs in worker processes, placed and scaled by a Policy.

    spawn() returns a Task at once; the job's function and arguments are
    pickled to its worker. It takes as many jobs as its workers have slots
    for, and refuses one more with NoSlotError: a Pool in front waits for a
    slot. A job's own spawn() with a target other than LOCAL is a job here
    too. It has no stop of its own: it stops with its runtime, or with the
    task that made it. A job no worker has yet fails then, and a running one
    ends its Task once its function has.

    Example:
        policy = Policy(max_workers=8)
        pool = Pool(Scheduler(rt, policy), policy.max_workers * policy.sync_slots)
        tasks = [pool.spawn(render, path) for path in paths]
        frames = [t.wait() for t in tasks]
    """

    # The call each worker process runs
    _worker = staticmethod(work)

    def __init__(
        self,
        rt: Runtime,
        policy: Policy = DEFAULT_POLICY,
        *,
        hooks: Hooks = DEFAULT_HOOKS,
        name: str = "sched",
    ) -> None:
        """Start serving on *rt* per *policy*; its min_workers start now, and
        *hooks* is called in every worker process.

        Raises:
            TypeError: If *hooks* are ``async def`` or cannot be pickled to a
                worker.
        """
        self._lg: Logger = LoggerFactory.derive(rt.lg, name)
        self._rt = rt
        self._policy = policy
        self._hooks = _fixed(hooks)
        self._name = name
        self._job_ids = itertools.count(1)
        self._worker_ids = itertools.count(1)
        # From the workers: READY, DONE, and each worker's own TaskDone
        self._events: Chan[Any] = Chan(None)
        self._queued: dict[Lane, deque[_Job]] = {lane: deque() for lane in Lane}
        # Jobs taken and not ended, per lane, against the slots its workers
        # can have at most: spawn() refuses one more (_take())
        self._taken = dict.fromkeys(Lane, 0)
        self._taking = threading.Lock()
        self._jobs: dict[int, _Job] = {}
        self._workers: dict[int, _Worker] = {}
        self._by_task: dict[int, int] = {}  # a worker's task id: its worker id
        self._unstarted = 0  # workers in a row that ended before ready
        # What it shut down with, None until then (_down): what a job ends
        # with that its stop ended
        self._down_error: BaseException | None = None
        self._drained = False  # shut down, and every worker has ended
        self._snapshot = Load(time.monotonic(), dict.fromkeys(Lane, 0), ())
        self._serving = rt.spawn(self._serve, name=name)
        # A scheduler made in a task stops with it; one that ended before, as it
        # failed, is not kept by that task
        maker = _running()
        if maker is not None:
            unwatch = maker.context._on_stop(self._stop_serving)
            self._serving._once_ended(unwatch)

    def _stop_serving(self) -> None:
        """rt-io: the task that made the scheduler was stopped, or has ended."""
        self._serving.cancel()

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> Task:
        """Run *fn*(*args*) as a job in a worker, and return its Task.

        The Task's cancel() stops the job and its kill() hard-stops it; it
        ends with the job's outcome. A job lost by its kill keeps its slot,
        and its worker takes no more jobs: see Task.lost. *name* and *done*
        are as for Runtime.spawn(). *target* is GLOBAL if None: the
        policy picks the worker. An ISOLATED job gets one of its own, outside
        max_workers, which kill() kills. *derive_lg* is the suffix of the
        job's logger below its worker's.

        Raises:
            TypeError: If *fn* cannot be pickled by name.
            ValueError: If *target* is LOCAL.
            NoSlotError: If every slot of the job's lane is taken.
            NotRunningError: If the scheduler is stopped; a RuntimeError.
        """
        return self._spawn_for(self, fn, args, name, done, target, derive_lg)

    def _spawn_for(
        self,
        spawner: Spawner,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """spawn(); a job's own spawn, from its worker, gives its Task's id as *task_id*."""
        # *spawner* is not used: a job's Task spawns nothing
        if self._stopped():
            raise NotRunningError("the scheduler is stopped")
        _check_picklable(fn)
        lane, suffix = self._policy.lane(fn), _lg_suffix(derive_lg)
        isolated = _job_target(target) is Target.ISOLATED
        job = _Job(next(self._job_ids), fn, args, lane, isolated, suffix)
        rt = self._rt
        self._take(job, 1)
        try:
            task = rt._spawn_for(rt, self._run, (job,), name, done, None, None, task_id)
        except BaseException:
            self._take(job, -1)
            raise
        # Its slot goes back as a Pool's does, and before one's: once its
        # call has ended, which for a lost job is when its function returns
        task._when_returned(functools.partial(self._take, job, -1))
        task.on_end(functools.partial(self._task_ended, task, job.id))
        return task

    def _take(self, job: _Job, count: int) -> None:
        """Count *job* in its lane's slots, or out (-1): NoSlotError if none is free."""
        if job.process:  # on a worker of its own: it takes none
            return
        lane, policy = job.lane, self._policy
        limit = policy.max_workers * policy.slots()[lane]
        with self._taking:
            if count > 0 and self._taken[lane] >= limit:
                raise NoSlotError(
                    f"the scheduler's {limit} {lane.value} slots are all taken: "
                    "spawn through a Pool, which waits for one, or raise the "
                    "policy's slots or max_workers"
                )
            self._taken[lane] += count

    def _task_ended(self, task: Task, jid: int, _: TaskDone) -> None:
        """*task*, job *jid*'s, ended, on any thread: one that was lost is the
        serving task's to act on."""
        if task.lost:
            with contextlib.suppress(ClosedError):  # drained: no worker is left
                self._events.send((LOST, jid), timeout=0)

    def load(self) -> Load:
        """The jobs waiting and the live workers, as last seen on the loop."""
        return self._snapshot

    def _stopped(self) -> bool:
        """True once the scheduler shut down, or its serving task was stopped."""
        return self._down or self._serving._t.stop.is_set()

    @property
    def _down(self) -> bool:
        """True once it shut down: nothing is placed, and spawn() refuses."""
        return self._down_error is not None

    # -- on the loop --------------------------------------------------------

    # Its stop reaches it as StoppedError from its wait for an event: a
    # cancel would end it at an await of its shutdown
    @uninterrupted
    async def _serve(self) -> None:
        """Handle the workers' events until stopped, then shut down and drain."""
        stop = this_task().stop
        try:
            self._dispatch()
            while not self._down:
                wait = self._policy.next_check(self._loaded())
                if wait is not None:
                    wait = max(wait, _MIN_CHECK)
                try:
                    event = await self._events.arecv(timeout=wait, stop=stop)
                except TimeoutError:  # The policy's next check is due
                    pass
                except StoppedError:  # This task stopped
                    return
                else:
                    self._serve_event(event, stop)
                self._retire()
                self._snapshot = self._loaded()
        except _WorkersNeverReadyError as e:
            self._fail(e.cause, str(e))
        except _RuntimeClosingError:
            # A worker wanted as the runtime shuts down, this task not
            # stopped yet: the stop, which the finally below carries out
            pass
        except Exception as e:  # The scheduler cannot go on: its jobs fail with it
            self._fail(e, "scheduler failed")
        finally:
            self._shut_down(StoppedError("the scheduler is stopped"))
            await self._until_drained()

    def _serve_event(self, event: Any, stop: StopSignal) -> None:
        """Handle *event*; one that comes with *stop* set hands out no job."""
        if stop.is_set():
            self._shut_down(StoppedError("the scheduler is stopped"))
        self._on(event)

    async def _until_drained(self) -> None:
        """Wait, through any cancel, until every worker has ended (_drain())."""
        loop = asyncio.get_running_loop()
        # A drain cancelled before its first step never ran: start it again
        while not self._drained:
            draining = loop.create_task(self._drain())
            await _until_ended(draining)

    async def _drain(self) -> None:
        """Handle the workers' events once shut down, until every worker has ended."""
        try:
            while self._workers:
                try:
                    event = await self._events.arecv()
                except asyncio.CancelledError:
                    continue
                self._on(event)
                self._snapshot = self._loaded()
        except Exception as e:
            self._lg.warning(
                "scheduler drain failed",
                extra={"exception": e, "jobs": sorted(self._jobs)},
            )
        finally:
            for job in list(self._jobs.values()):
                self._finish(job, None, self._down_error)
            self._events.close()
            self._snapshot = self._loaded()
            self._drained = True

    async def _run(self, job: _Job) -> Any:
        """A job's Task: queue *job*, wait for its outcome, return or raise it."""
        job.ended = asyncio.get_running_loop().create_future()
        self._submit(job)
        try:
            await job.ended
        except asyncio.CancelledError:
            if not await self._job_cancelled(job):
                raise
        assert job.outcome is not None  # set as the job ended (_finish())
        result, error = job.outcome
        if error is not None:
            raise error
        return result

    async def _job_cancelled(self, job: _Job) -> bool:
        """Tell *job*'s worker to stop it and wait for its end; True if the job
        ended with a result or error of its own, not as stopped."""
        self._tell(job)
        if job.id in self._jobs:  # Sent: its worker reports its end
            # The cancel cancelled the future awaited: a new one for the
            # end, which _finish() sets on this same loop
            ended = job.ended = asyncio.get_running_loop().create_future()
            while not ended.done():
                try:
                    await asyncio.shield(ended)
                except asyncio.CancelledError:  # a further cancel, or a kill
                    self._tell(job)
        outcome = job.outcome
        return outcome is not None and not isinstance(outcome[1], _STOPS)

    def _submit(self, job: _Job) -> None:
        """Queue *job*, or start an ISOLATED one's own worker, and dispatch."""
        if self._stopped():
            self._finish(job, None, StoppedError("the scheduler is stopped"))
            return
        self._jobs[job.id] = job
        if not job.process:
            self._queued[job.lane].append(job)
        self._lg.trace(
            "job queued",
            extra={"job": job.id, "lane": job.lane.value, "process": job.process},
        )
        try:
            if job.process:
                self._start_worker(dedicated_job=job)
            self._dispatch()
        except _RuntimeClosingError:  # the runtime is shutting down: as in _serve()
            self._serving.cancel()
        except Exception as e:
            self._fail(e, "scheduler failed")
            self._serving.cancel()

    def _dispatch(self) -> None:
        """Place the waiting jobs the policy finds a worker for; start workers."""
        for lane, queue in self._queued.items():
            while queue:
                wid = self._policy.place(lane, self._loaded())
                if wid is None:
                    break
                self._send(queue.popleft(), self._placed(wid, lane))
        for _ in range(self._policy.start(self._loaded())):
            self._start_worker()
        self._snapshot = self._loaded()

    def _placed(self, wid: int, lane: Lane) -> _Worker:
        """Worker *wid*; ValueError unless it is live with a free *lane* slot."""
        w = self._workers.get(wid)
        if w is None or w.retiring or w.load().free(lane) <= 0:
            raise ValueError(
                f"policy placed a job on worker {wid}: no free {lane.value} slot"
            )
        return w

    def _send(self, job: _Job, w: _Worker) -> None:
        """Hand a copy of *job* to *w*; one that does not pickle fails the job."""
        try:  # Any error copying is the job's, a TimeoutError too
            fn, args = _copied((job.fn, job.args))
        except Exception as e:
            self._finish(job, None, e)
            return
        try:
            w.send(job.lane, (job.id, fn, args, job.lg_suffix))
        except TimeoutError:  # A full async lane; a sync job is never refused
            raise
        except Exception as e:
            self._finish(job, None, e)
            return
        job.worker = w.id
        w.jobs.add(job.id)
        w.running[job.lane] += 1
        w.idle_since = None
        self._lg.trace(
            "job placed",
            extra={"job": job.id, "worker": w.id, "lane": job.lane.value},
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
        dedicated = dedicated_job is not None
        task = self._spawn_worker(
            wid, async_lane, control, slots[Lane.ASYNC], dedicated
        )
        self._workers[wid] = _Worker(
            wid, task, async_lane, control, slots, dedicated_job
        )
        self._by_task[task.id] = wid
        self._lg.trace(
            "worker started",
            extra={
                "worker": wid,
                "task_id": task.id,
                "job": None if dedicated_job is None else dedicated_job.id,
            },
        )

    def _spawn_worker(
        self,
        wid: int,
        async_lane: Chan[Job],
        control: Chan[Control],
        async_slots: int,
        dedicated: bool,
    ) -> Task:
        """Spawn worker *wid*'s process task on the scheduler's runtime."""
        # The scheduler is its spawner: what a job there spawns with a target
        # other than LOCAL is a job here (_spawn_for())
        events, hooks = self._events, self._hooks
        args = (wid, async_lane, control, events, async_slots, hooks, dedicated)
        name, lg = f"{self._name}-worker-{wid}", f"worker-{wid}"
        try:
            return self._rt._spawn_for(
                self, self._worker, args, name, events, Target.ISOLATED, lg
            )
        except NotRunningError as e:  # only this refusal is the runtime shutting down
            raise _RuntimeClosingError from e

    def _on(self, event: Any) -> None:
        """Handle a worker's event: ready, a job's end, or its own end."""
        if isinstance(event, TaskDone):
            self._worker_ended(event)
        elif event[0] == READY:
            self._worker_ready(event[1])
        elif event[0] == DONE:
            _, jid, result, error = event
            self._job_done(jid, result, error)
        elif event[0] == LOST:
            self._job_lost(event[1])
        if not self._down:
            self._dispatch()

    def _worker_ready(self, wid: int) -> None:
        """Mark worker *wid* ready; a dedicated one gets its job, or is closed."""
        w = self._workers.get(wid)
        if w is None:
            return
        w.ready, w.idle_since = True, time.monotonic()
        self._lg.trace("worker ready", extra={"worker": w.id})
        job = w.dedicated_job
        if job is None:
            self._unstarted = 0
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
        if self._down_error is not None and isinstance(error, _STOPS):
            error = self._down_error
        w = self._workers.get(job.worker) if job.worker is not None else None
        if w is not None:
            w.jobs.discard(jid)
            w.lost.discard(jid)
            w.running[job.lane] -= 1
            if not any(w.running.values()):
                w.idle_since = time.monotonic()
            if w.dedicated_job is not None:
                self._close(w)
            self._kill_if_only_lost(w)
        self._lg.trace(
            "job ended",
            extra={
                "job": jid,
                "worker": job.worker,
                "error": type(error).__name__ if error else None,
            },
        )
        self._finish(job, result, error)

    def _job_lost(self, jid: int) -> None:
        """Job *jid* was lost, and runs on in its worker: it keeps its slot,
        and the worker is retired, and killed once its other jobs have ended."""
        job = self._jobs.get(jid)
        w = None if job is None or job.worker is None else self._workers.get(job.worker)
        if w is None or jid in w.lost:
            return
        w.lost.add(jid)
        self._lg.warning("job lost", extra={"job": jid, "worker": w.id})
        self._close(w)
        self._kill_if_only_lost(w)

    def _kill_if_only_lost(self, w: _Worker) -> None:
        """Kill *w* if lost jobs are all it still runs: nothing else ends them."""
        if w.lost and w.jobs <= w.lost:
            w.task.kill()

    def _worker_ended(self, end: TaskDone) -> None:
        """Fail the ended worker's unfinished jobs; raise _WorkersNeverReadyError
        at _UNSTARTED_LIMIT shared workers in a row ended before ready."""
        wid = self._by_task.pop(end.task_id, None)
        w = self._workers.pop(wid, None) if wid is not None else None
        if w is None:
            return
        error = end.error or RuntimeError(f"worker {wid} exited")
        if self._down_error is not None:
            error = self._down_error
        self._lg.trace(
            "worker ended",
            extra={"worker": wid, "jobs": sorted(w.jobs), "error": end.error},
        )
        # A dedicated worker's job, not sent yet if it died before ready
        dedicated = w.dedicated_job
        ended = w.jobs if dedicated is None else w.jobs | {dedicated.id}
        for jid in list(ended):
            job = self._jobs.get(jid)
            if job is not None:
                self._finish(job, None, error)
        if self._down:
            return  # stopped before it was ready: not one that cannot start
        if dedicated is None and not w.ready and not w.retiring:
            self._unstarted += 1
            if self._unstarted >= _UNSTARTED_LIMIT:
                raise _WorkersNeverReadyError(error)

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

    def _tell(self, job: _Job) -> None:
        """Drop *job* if no worker has it; else tell its worker to stop or kill it."""
        if job.worker is None:
            self._unsend(job)
            return
        w = self._workers.get(job.worker)
        level = TOLD_KILL if was_killed() else TOLD_CANCEL
        if w is None or job.told >= level:
            return
        job.told = level
        if level == TOLD_KILL and w.dedicated_job is job:
            w.task.kill()
        else:
            kind = KILL if level == TOLD_KILL else CANCEL
            w.control.send((kind, job.id), timeout=0)
        self._lg.trace(
            "job told to stop",
            extra={"job": job.id, "worker": w.id, "kill": level == TOLD_KILL},
        )

    def _unsend(self, job: _Job) -> None:
        """Drop *job*, which no worker has, and retire a worker started for it."""
        if job.process:
            for each in list(self._workers.values()):
                if each.dedicated_job is job:
                    self._close(each)
        with contextlib.suppress(ValueError):
            self._queued[job.lane].remove(job)
        self._jobs.pop(job.id, None)

    def _finish(self, job: _Job, result: Any, error: BaseException | None) -> None:
        self._jobs.pop(job.id, None)
        if job.outcome is None:
            job.outcome = (result, error)
        if job.ended is not None and not job.ended.done():
            job.ended.set_result(None)

    def _fail(self, error: BaseException, message: str) -> None:
        """Log *error* and shut down with it, unless shut down already."""
        if self._down:
            return
        self._lg.warning(message, extra={"exception": error})
        self._shut_down(error)

    def _shut_down(self, error: BaseException) -> None:
        """Once: tell every worker to stop; fail with *error* jobs no worker has."""
        if self._down:
            return
        self._down_error = error
        for job in list(self._jobs.values()):
            if job.worker is None:
                self._finish(job, None, error)
        for queue in self._queued.values():
            queue.clear()
        for w in self._workers.values():
            w.task.cancel()
        self._snapshot = self._loaded()

    def _loaded(self) -> Load:
        workers = tuple(w.load() for w in self._workers.values() if not w.retiring)
        queued = {lane: len(queue) for lane, queue in self._queued.items()}
        return Load(time.monotonic(), queued, workers)


async def _until_ended(future: asyncio.Future[Any]) -> None:
    """Await until *future* is done, through any cancel of the awaiting task."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            continue


def _fixed(hooks: Hooks) -> Hooks:
    """A copy of *hooks*, which a later change to them does not reach; raise
    TypeError if one is async def, or they cannot be pickled to a worker."""
    for name in ("on_worker_setup", "on_worker_shutdown"):
        # Read from the instance, which may hold one of its own
        _refuse_async(name, getattr(hooks, name))
    try:
        # As a process task's arguments cross: its channels kept as themselves
        copy: Hooks = _copied(hooks)
    except Exception as e:
        raise TypeError(f"hooks are pickled to its workers: {e}") from e
    return copy


def _refuse_async(name: str, hook: Callable[..., Any]) -> None:
    """Raise TypeError if *hook* is async def: called, never awaited or
    iterated, its body would never run."""
    if inspect.iscoroutinefunction(hook):
        kind = "a coroutine function"
    elif inspect.isasyncgenfunction(hook):
        kind = "an async generator function"
    else:
        return
    raise TypeError(f"hooks are called as functions: {name} is {kind}")


def _job_target(target: object) -> Target:
    """Scheduler.spawn()'s *target*, GLOBAL for None; ValueError if LOCAL."""
    checked = _task_target(target, Target.GLOBAL)
    if checked is Target.LOCAL:
        raise ValueError("a job runs in a worker process: it cannot be LOCAL")
    return checked


def _check_picklable(fn: Callable[..., Any]) -> None:
    """Raise TypeError if *fn* cannot be pickled to a worker."""
    try:
        pickle.dumps(fn)
    except Exception as e:
        raise TypeError(
            f"a job's function is pickled to its worker: {fn!r} cannot be: {e}"
        ) from e
