# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: jobs run in worker processes, so the process that schedules them
only coordinates. The home of every channel its workers use, and every
child's link, are served there; work that held its GIL would slow every
worker down.

Its state lives on the runtime's event loop thread: the task serving the
workers' events and each job's task both run there, so no lock guards it."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import itertools
import pickle
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from ...log import Logger, LoggerFactory
from ..chan import Chan, ClosedError
from ..chan.chan import _copied
from ..core.runtime import Runtime
from ..core.task import Task, TaskDone
from ..current import _current_token
from ..errors import StoppedError
from ..stop import StopToken
from .policy import DEFAULT_POLICY, Lane, Load, Policy, WorkerLoad
from .worker import CANCEL, DONE, READY, Job, work

# Shared workers in a row that end before they are ready, none ready between,
# at which the scheduler stops: whatever kills them is not going away, and the
# jobs waiting would wait for good while one worker after another starts. A
# dedicated worker is not counted: its death fails its own job, none waits on it
_UNSTARTED_LIMIT = 3

# What a cancelled job ends with when its stop itself ended it: neither a
# result nor an error of its own
_STOPS = (asyncio.CancelledError, StoppedError)


class _WorkersNeverReadyError(Exception):
    """Ends the serving task: workers keep ending before they are ready."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"{_UNSTARTED_LIMIT} workers ended before they were ready")
        self.cause = cause  # what ended the last of them


class _Job:
    """A job, from spawn() to its outcome: its worker once placed."""

    __slots__ = (
        "id",
        "fn",
        "args",
        "lane",
        "process",
        "future",
        "worker",
        "outcome",
    )

    def __init__(
        self,
        jid: int,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        lane: Lane,
        process: bool,
    ) -> None:
        self.id = jid
        self.fn = fn
        self.args = args
        self.lane = lane
        self.process = process  # on a worker of its own, started for it
        # (result, error), set on the loop; made there by the job's task
        self.future: asyncio.Future[tuple[Any, BaseException | None]] | None = None
        self.worker: int | None = None
        # (result, error) once it has ended, kept apart from the future: a
        # cancel cancels the future its Task awaits, not what the job ended with
        self.outcome: tuple[Any, BaseException | None] | None = None


class _Worker:
    """A worker process as the scheduler holds it: its task, its lanes and
    control channel, and the jobs it was sent."""

    def __init__(
        self,
        wid: int,
        task: Task,
        lanes: dict[Lane, Chan[Job]],
        control: Chan[tuple[str, int]],
        slots: dict[Lane, int],
        dedicated_job: _Job | None,
    ) -> None:
        self.id = wid
        self.task = task
        self.lanes = lanes
        self.control = control
        self.slots = slots
        # The process=True job it was started for, which alone runs on it
        self.dedicated_job = dedicated_job
        self.running = dict.fromkeys(Lane, 0)
        self.jobs: set[int] = set()
        self.ready = False
        self.retiring = False
        self.idle_since: float | None = None

    def load(self) -> WorkerLoad:
        return WorkerLoad(
            self.id,
            self.ready,
            dict(self.slots),
            dict(self.running),
            self.idle_since,
            dedicated=self.dedicated_job is not None,
        )

    def close(self) -> None:
        """Close its lanes and control: it drains them, then exits."""
        chans: list[Chan[Any]] = [*self.lanes.values(), self.control]
        for chan in chans:
            chan.close()


class Scheduler:
    """Runs jobs in worker processes, placed and scaled by a Policy. spawn()
    returns a Task at once, waited for and cancelled as any; the job runs in
    a worker, as a task on the worker's own runtime: a plain function on a
    thread there, a coroutine function on its loop.

    A job's function and arguments are pickled to its worker: the function is
    defined at module level, and the arguments are small. A job given a path,
    a key or a Lazy loads its data in the worker; one given the data has it
    pickled through the scheduling process, which serves every worker.

    stop() tells the workers to stop: a job no worker has yet fails, and a
    running one ends its Task once its function has, with what the function
    did after being told to stop; the runtime's stop does the same.

    It logs under its runtime's logger: its decisions on <runtime>/<name>, at
    trace level, each job queued, placed and ended, each worker started,
    ready, retired and ended; each worker, and the jobs it runs, on
    <runtime>/worker-<id>. A runtime from runtime.Factory logs as runtime.

    Example:
        sched = Scheduler(rt)  # or Scheduler(rt, Policy(max_workers=8))
        tasks = [sched.spawn(render, path) for path in paths]
        frames = [t.wait() for t in tasks]
    """

    # The call each worker process runs
    _worker = staticmethod(work)

    def __init__(
        self, rt: Runtime, policy: Policy = DEFAULT_POLICY, *, name: str = "sched"
    ) -> None:
        """A scheduler running jobs on workers that *rt* starts as process
        tasks, deciding per *policy*, the defaults unless given; its
        *min_workers* start now."""
        self._lg: Logger = LoggerFactory.derive(rt.lg, name)
        self._rt = rt
        self._policy = policy
        self._name = name
        self._job_ids = itertools.count(1)
        self._worker_ids = itertools.count(1)
        # From the workers: READY, DONE, and each worker's own TaskDone
        self._events: Chan[Any] = Chan(None)
        self._queued: dict[Lane, deque[_Job]] = {lane: deque() for lane in Lane}
        self._jobs: dict[int, _Job] = {}
        self._workers: dict[int, _Worker] = {}
        self._by_task: dict[int, int] = {}  # a worker's task id: its worker id
        self._unstarted = 0  # workers in a row that ended before ready
        self._closed = False  # spawn() refuses: stop() was called, or shut down
        self._down = False  # shut down: workers told to stop, nothing placed
        # What it shut down with: what a job ends with that its stop ended
        self._down_error: BaseException | None = None
        self._drained_out = False  # shut down, and every worker has ended
        self._snapshot = Load(time.monotonic(), dict.fromkeys(Lane, 0), ())
        # What the serving task and every worker derive from, given
        # explicitly: a worker started from a job's task would otherwise derive
        # from that task's token, and stop as the job ends. A scheduler made in
        # a task stops with it
        parent = _current_token()
        self._token = StopToken() if parent is None else parent.child()
        self._serving = rt.spawn(self._serve, name=name, token=self._token)

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
    ) -> Task:
        """Run *fn*(*args*) as a job in a worker. Returns its Task, a task of
        the scheduling runtime's: its *name*, its *done* channel, its
        cancel(), which tells the worker to stop the job; the Task ends once
        the job has, or at once if no worker had it yet. Its outcome is the
        job's, cancelled or not: what the function returned or raised, or
        StoppedError if its stop ended it.

        With *process*, the job runs on a worker process of its own, as
        Runtime.spawn(process=True) gives a task one: started for it at once,
        outside the policy's max_workers, given no other job, and retired as
        the job ends. Its death fails that job alone.

        Raises:
            TypeError: If *fn* cannot be pickled by name.
            RuntimeError: If the scheduler is stopped.
        """
        if self._stopped():
            raise RuntimeError("the scheduler is stopped")
        _check_picklable(fn)
        job = _Job(next(self._job_ids), fn, args, self._policy.lane(fn), process)
        return self._rt.spawn(self._run, job, name=name, done=done)

    def load(self) -> Load:
        """The jobs waiting and the live workers, as last seen on the loop."""
        return self._snapshot

    def stop(self) -> None:
        """Tell every worker to stop, and return without waiting for them;
        spawn() refuses from now on. A job no worker has yet fails with
        StoppedError: it never runs. A running job's Task ends once its
        function has, with what the function did after being told to stop:
        its result, its error, or StoppedError if the stop ended it. A worker
        whose function ignores the stop is killed after the runtime's
        stop_timeout, as the runtime's stop() ends a process task: that
        job's Task ends then, with StoppedError."""
        self._closed = True
        self._serving.cancel()

    def _stopped(self) -> bool:
        """True once stop() was called, the scheduler shut down, or its token
        was stopped: also before its loop task ever ran, which a loop task
        whose token is stopped by then never does."""
        return self._closed or self._token.is_set()

    # -- on the loop --------------------------------------------------------

    async def _serve(self) -> None:
        """The workers' events, until stopped: each updates the state and
        dispatches. Between events, waits no longer than the policy's next
        check. Workers that keep ending before they are ready stop it too,
        the jobs not ended failing with what ended the last of them; so does
        an error here, a policy's or a worker's spawn, the jobs failing with
        it. Either is logged: nothing waits for this task. This task stopped,
        the wait for an event may raise StoppedError ahead of the loop's
        cancel: a stop, not a failure. However it ends, it ends once every
        worker has (_drained()): a job's Task ends with its job, not before."""
        try:
            self._dispatch()
            while True:
                wait = self._policy.next_check(self._loaded())
                try:
                    event = await self._events.arecv(timeout=wait)
                except TimeoutError:  # The policy's next check is due
                    pass
                except StoppedError:  # This task stopped
                    return
                else:
                    self._on(event)
                self._retire()
                self._snapshot = self._loaded()
        except _WorkersNeverReadyError as e:
            self._fail(e.cause, str(e))
        except Exception as e:  # The scheduler cannot go on: its jobs fail with it
            self._fail(e, "scheduler failed")
        finally:
            self._shut_down(StoppedError("the scheduler is stopped"))
            await self._drained()

    async def _drained(self) -> None:
        """Shut down, wait until every worker has ended (_drain()). The drain
        runs as an asyncio task in an empty context: this task's token is
        stopped, which would end its wait for an event at once. Waited for
        through any further cancel of this task, as a job's Task waits for
        its job's end. The loop's stop cancels every task on it: a drain it
        cancels before its first step never ran, and is started again."""
        loop = asyncio.get_running_loop()
        while not self._drained_out:
            draining = loop.create_task(self._drain(), context=contextvars.Context())
            await _ended(draining)

    async def _drain(self) -> None:
        """The workers' events once shut down, until every worker has ended:
        a job its stopped worker still reports ends with that outcome, and
        one whose worker ends first, with what the scheduler shut down with.
        Nothing is placed or started any more. A cancel, the loop's as it
        stops, ends no wait here: the jobs' Tasks wait on this. A job left
        when it ends, an error here, fails as the scheduler did: none waits
        for good."""
        try:
            while self._workers:
                try:
                    event = await self._events.arecv()
                except asyncio.CancelledError:
                    continue
                self._on(event)
        finally:
            for job in list(self._jobs.values()):
                self._finish(job, None, self._down_error)
            self._events.close()
            self._snapshot = self._loaded()
            self._drained_out = True

    async def _run(self, job: _Job) -> Any:
        """A job's Task: queue it, then wait for its outcome. Cancelled, it
        ends once the job has, with what the job did (_cancelled()): its
        result, its error, or as stopped."""
        job.future = asyncio.get_running_loop().create_future()
        self._submit(job)
        try:
            result, error = await job.future
        except asyncio.CancelledError:
            outcome = await self._cancelled(job)
            if outcome is None:
                raise
            result, error = outcome
        if error is not None:
            raise error
        return result

    async def _cancelled(self, job: _Job) -> tuple[Any, BaseException | None] | None:
        """*job*'s Task was cancelled: tell its worker to stop it, and wait
        until it has ended there, as any task ends with its call; a job not
        sent to a worker yet never runs, and is not waited for.

        Returns:
            What the job did once told to stop, as any task's outcome: its
            (result, error) if it returned or raised an error of its own.
            None if the stop itself ended it, or it never ran: the Task ends
            as stopped.
        """
        self._cancel(job)
        if job.id in self._jobs:  # Sent: its worker reports its end
            # The cancel cancelled the future awaited: a new one for the
            # end, which _finish() sets on this same loop
            job.future = asyncio.get_running_loop().create_future()
            await _ended(job.future)
        outcome = job.outcome
        if outcome is None or isinstance(outcome[1], _STOPS):
            return None
        return outcome

    def _submit(self, job: _Job) -> None:
        """Queue *job*, or start its own worker for a process=True one, and
        dispatch. An error dispatching stops the scheduler as one on the
        serving task does, *job* and every other job not ended failing with
        it: none is left queued, to be placed later all the same."""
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
        except Exception as e:
            self._fail(e, "scheduler failed")
            self._serving.cancel()

    def _dispatch(self) -> None:
        """Place the jobs waiting while the policy finds them a worker, then
        start the workers it asks for."""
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
        """The worker the policy placed a job on, checked.

        Raises:
            ValueError: If it is not a live, ready worker with a free slot.
        """
        w = self._workers.get(wid)
        if w is None or w.retiring or w.load().free(lane) <= 0:
            raise ValueError(
                f"policy placed a job on worker {wid}: no free {lane.value} slot"
            )
        return w

    def _send(self, job: _Job, w: _Worker) -> None:
        """Hand *job* to *w*: its lane has room, as it has a slot free. Its
        function and arguments go as a copy made here: one that does not
        pickle, or does not unpickle, fails the job here, not in the worker's
        receive, where the job would be lost with them; and a caller changing
        them later, a partial's bound list say, changes nothing sent."""
        try:  # Any error copying is the job's, a TimeoutError too
            fn, args = _copied((job.fn, job.args))
        except Exception as e:
            self._finish(job, None, e)
            return
        try:
            w.lanes[job.lane].send((job.id, fn, args), timeout=0)
        except TimeoutError:  # A full lane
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
        """Start a worker with the policy's slots; or, for *dedicated_job*,
        a job of process=True, one slot in its lane and none in the other."""
        wid = next(self._worker_ids)
        if dedicated_job is None:
            slots = self._policy.slots()
        else:
            slots = {lane: int(lane == dedicated_job.lane) for lane in Lane}
        lanes: dict[Lane, Chan[Job]] = {lane: Chan(slots[lane]) for lane in Lane}
        control: Chan[tuple[str, int]] = Chan(None)
        task = self._rt.spawn(
            self._worker,
            wid,
            (lanes[Lane.SYNC], lanes[Lane.ASYNC]),
            control,
            self._events,
            (slots[Lane.SYNC], slots[Lane.ASYNC]),
            name=f"{self._name}-worker-{wid}",
            process=True,
            done=self._events,
            derive_lg=f"worker-{wid}",
            token=self._token,
        )
        self._workers[wid] = _Worker(wid, task, lanes, control, slots, dedicated_job)
        self._by_task[task.id] = wid
        self._lg.trace(
            "worker started",
            extra={
                "worker": wid,
                "task_id": task.id,
                "job": None if dedicated_job is None else dedicated_job.id,
            },
        )

    def _on(self, event: Any) -> None:
        """A worker's event: ready, a job's end, or its own end. Shut down,
        nothing is dispatched on it."""
        if isinstance(event, TaskDone):
            self._worker_ended(event)
        elif event[0] == READY:
            self._worker_ready(event[1])
        elif event[0] == DONE:
            _, jid, result, error = event
            self._job_done(jid, result, error)
        if not self._down:
            self._dispatch()

    def _worker_ready(self, wid: int) -> None:
        """Worker *wid* takes jobs: a dedicated one gets its job now, or, the
        job gone meanwhile (cancelled, or failed as it was sent), is closed."""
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
        """A job ended in its worker: its slot is free, and its Task ends with
        the outcome, cancelled or not. A dedicated worker goes with it. Shut
        down, a job its stop ended ends with what the scheduler shut down
        with: its failure, if it failed."""
        job = self._jobs.get(jid)
        if job is None:
            return
        if self._down_error is not None and isinstance(error, _STOPS):
            error = self._down_error
        w = self._workers.get(job.worker) if job.worker is not None else None
        if w is not None:
            w.jobs.discard(jid)
            w.running[job.lane] -= 1
            if not any(w.running.values()):
                w.idle_since = time.monotonic()
            if w.dedicated_job is not None:
                self._close(w)
        self._lg.trace(
            "job ended",
            extra={
                "job": jid,
                "worker": job.worker,
                "error": type(error).__name__ if error else None,
            },
        )
        self._finish(job, result, error)

    def _worker_ended(self, end: TaskDone) -> None:
        """A worker's process task ended: retired, stopped, or dead. Its jobs
        not ended fail with what ended it; shut down, with what the scheduler
        shut down with.

        Raises:
            _WorkersNeverReadyError: If it is the last of _UNSTARTED_LIMIT shared
                workers in a row to end before it was ready.
        """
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
        """Close the workers the policy retires: each drains, then exits. A
        dedicated worker is the scheduler's to retire, as its job ends: one
        the policy names is left running."""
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

    def _cancel(self, job: _Job) -> None:
        """A job's Task was cancelled: take it from its queue, or stop the
        worker started for it, if not sent yet; else tell its worker to stop
        it, whose DONE then frees the slot."""
        if job.worker is None:
            if job.process:
                for each in list(self._workers.values()):
                    if each.dedicated_job is job:
                        self._close(each)
            with contextlib.suppress(ValueError):
                self._queued[job.lane].remove(job)
            self._jobs.pop(job.id, None)
            return
        w = self._workers.get(job.worker)
        if w is not None:
            with contextlib.suppress(ClosedError):  # retiring: the job ends anyway
                w.control.send((CANCEL, job.id), timeout=0)
            self._lg.trace("job cancelled", extra={"job": job.id, "worker": w.id})

    def _finish(self, job: _Job, result: Any, error: BaseException | None) -> None:
        self._jobs.pop(job.id, None)
        if job.outcome is None:
            job.outcome = (result, error)
        if job.future is not None and not job.future.done():
            job.future.set_result((result, error))

    def _fail(self, error: BaseException, message: str) -> None:
        """The scheduler cannot go on: log *error*, then shut down, the jobs
        not ended failing with it. Shut down already, what failed since is
        what the shutdown left behind, a closed channel: not logged."""
        if self._down:
            return
        self._lg.warning(message, extra={"exception": error})
        self._shut_down(error)

    def _shut_down(self, error: BaseException) -> None:
        """Stop every worker, ending by force one still running the runtime's
        stop_timeout on, and fail with *error* every job no worker has: it
        never runs. A job a worker has ends with it there, which the serving
        task waits for (_drain()). Once; a shutdown after the first finds
        nothing left."""
        if self._down:
            return
        self._down = True
        self._closed = True
        self._down_error = error
        for job in list(self._jobs.values()):
            if job.worker is None:
                self._finish(job, None, error)
        for queue in self._queued.values():
            queue.clear()
        for w in self._workers.values():
            w.task.stop(self._rt.config.stop_timeout)
        self._snapshot = self._loaded()

    def _loaded(self) -> Load:
        workers = tuple(w.load() for w in self._workers.values() if not w.retiring)
        queued = {lane: len(queue) for lane, queue in self._queued.items()}
        return Load(time.monotonic(), queued, workers)


async def _ended(future: asyncio.Future[Any]) -> None:
    """Await until *future* is set, through any further cancel: the job was
    told to stop already, and its Task ends only with it. Shielded, as a
    cancel would otherwise cancel *future* itself."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            continue


def _check_picklable(fn: Callable[..., Any]) -> None:
    """Refuse a function no worker could import by name.

    Raises:
        TypeError: If pickling *fn* fails.
    """
    try:
        pickle.dumps(fn)
    except Exception as e:
        raise TypeError(
            f"a job's function is pickled to its worker: {fn!r} cannot be: {e}"
        ) from e
