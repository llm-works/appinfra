# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's worker, from both sides.

In the scheduling process: _Job and _Worker, a job and a worker process as
the Scheduler holds them. In the worker process: work(), a process task that
runs the sync jobs its control Chan brings and the async jobs from its lane,
and sends each outcome back."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import threading
import traceback
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..chan import Chan
from ..core.args import _async_callable
from ..core.ends import _late
from ..core.task import Task, TaskContext, TaskDone, this_task
from ..core.uninterrupted import uninterrupted
from ..errors import StoppedError
from ..stop import StopToken
from .hooks import Hooks, WorkerInfo
from .policy import Lane, WorkerLoad

# A job as a lane carries it: its id, the function, its arguments, and the
# suffix of its logger below its worker's, if it has one of its own
Job = tuple[int, Callable[..., Any], tuple[Any, ...], str | None]

# What a worker sends the scheduling process
READY = "ready"  # (READY, worker id): it takes jobs from now on
DONE = "done"  # (DONE, job id, result, error)
# (LOST, job id): the job was lost, and its call runs on. Also sent in the
# scheduling process, as the job's Task there is lost
LOST = "lost"

# What the scheduling process sends a worker on its control Chan, each with
# what it is about. An async job comes on the worker's lane instead, to its
# runners on the loop
Control = tuple[str, Any]
JOB = "job"  # (JOB, job): a sync job to start
CANCEL = "cancel"  # (CANCEL, job id)
KILL = "kill"  # (KILL, job id), the job's hard stop
CLOSE = "close"  # (CLOSE, None): no sync job comes after

# How far a job was told to stop (_Job.told)
TOLD_CANCEL, TOLD_KILL = 1, 2

# The task id the sync jobs' end carries among the runners' ends: no task's,
# as task ids start at 1
_SYNC_END_ID = 0


# -- in the scheduling process ------------------------------------------------


class _Job:
    """A job, from spawn() to its outcome: its worker once placed."""

    __slots__ = (
        "id",
        "fn",
        "args",
        "lane",
        "process",
        "lg_suffix",
        "ended",
        "worker",
        "outcome",
        "told",
    )

    def __init__(
        self,
        jid: int,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        lane: Lane,
        process: bool,
        lg_suffix: str | None,
    ) -> None:
        self.id = jid
        self.fn = fn
        self.args = args
        self.lane = lane
        self.process = process  # on a worker of its own, started for it
        self.lg_suffix = lg_suffix  # spawn()'s derive_lg
        # Set on the loop as the job ends, to wake its Task, which made it
        # there; and makes another after a cancel, which cancels this one
        self.ended: asyncio.Future[None] | None = None
        self.worker: int | None = None
        # (result, error) once it has ended: what its Task ends with
        self.outcome: tuple[Any, BaseException | None] | None = None
        # What its worker was told last: nothing, TOLD_CANCEL or TOLD_KILL,
        # each sent once
        self.told = 0


class _Worker:
    """A worker process as the scheduler holds it."""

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
        # The process=True job it was started for, which alone runs on it
        self.dedicated_job = dedicated_job
        self.running = dict.fromkeys(Lane, 0)
        self.jobs: set[int] = set()
        # Those of its jobs that were lost and run on: they keep their slots
        self.lost: set[int] = set()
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

    def send(self, lane: Lane, job: Job) -> None:
        """Hand *job* over without waiting: a sync one on the control Chan,
        an async one on the lane. Only the lane is bounded by the worker's
        slots: the sync slots are the scheduler's to check (_placed())."""
        if lane is Lane.SYNC:
            self.control.send((JOB, job), timeout=0)
        else:
            self.async_lane.send(job, timeout=0)

    def close(self) -> None:
        """Send it no more jobs: it ends the jobs it has, then exits."""
        self.async_lane.close()
        self.control.send((CLOSE, None), timeout=0)


# -- in the worker process ----------------------------------------------------


class _Running:
    """The jobs a worker runs, by id, and the ids cancelled before they ran."""

    def __init__(self, me: TaskContext, events: Chan[Any], lg_suffix: str) -> None:
        self._me = me  # the worker's own task
        self._events = events
        # Each job logs as its worker does, or under its own suffix below it
        self._lg_suffix = lg_suffix
        self._lock = threading.Lock()  # guards everything below
        self._tasks: dict[int, Task] = {}
        # Jobs cancelled before their task was spawned: an async job's cancel
        # comes on the control Chan, so it may come before a runner takes the
        # job from the lane, and a coroutine function's sync job's before its
        # follower spawns it (_SyncJobs keeps the window before that)
        self._cancelled: set[int] = set()

    def spawn(
        self, jid: int, fn: Callable[..., Any], args: tuple[Any, ...], own: str | None
    ) -> Task | None:
        """Spawn job *jid*'s call as a task and keep it, logging under *own*
        below the worker if given; None if it was cancelled before."""
        suffix = self._lg_suffix if own is None else f"{self._lg_suffix}/{own}"
        spawner = this_task()
        with self._lock:
            if jid in self._cancelled:
                self._cancelled.discard(jid)
                return None
            # With its runner's token, the worker's below it: the worker's
            # stop is the job's
            task = self._tasks[jid] = spawner.spawn(
                fn, *args, name=f"job-{jid}", token=spawner.token, derive_lg=suffix
            )
            return task

    def follow(self, jid: int, task: Task) -> None:
        """Report how job *jid*'s *task* ended after all, should it be lost."""
        task._when_returned(functools.partial(self._returned, jid, task))

    def _returned(self, jid: int, task: Task) -> None:
        """Job *jid*'s call has ended, on its thread or the loop."""
        if task.lost:
            end = _late(task._t)
            # As the worker's own: the job's runner may have ended, and its stop
            # would end the send
            with contextlib.suppress(RuntimeError):  # the worker is ending
                self._me.spawn(
                    _areport,
                    self._events,
                    jid,
                    end.result,
                    end.error,
                    token=self._me.token,
                )

    def finish(self, jid: int) -> None:
        with self._lock:
            self._tasks.pop(jid, None)

    def cancel(self, jid: int) -> None:
        """Cancel job *jid*: now if it runs, else as it is taken."""
        with self._lock:
            task = self._tasks.get(jid)
            if task is None:
                self._cancelled.add(jid)
                return
        task.cancel()

    def kill(self, jid: int) -> None:
        """Hard-stop job *jid* if it runs; one not taken yet never runs."""
        with self._lock:
            task = self._tasks.get(jid)
            if task is None:
                self._cancelled.add(jid)
                return
        task.kill()


class _SyncJobs:
    """A worker's sync jobs: each a task started on the control thread, which
    reports its own outcome from its thread; a coroutine function's is spawned
    on the loop by a follower, which awaits it and reports. No thread waits
    for one."""

    def __init__(
        self, running: _Running, events: Chan[Any], ended: Chan[TaskDone]
    ) -> None:
        self._running = running
        self._events = events
        self._ended = ended  # gets one end, once closed with no job left
        self._lock = threading.Lock()  # guards everything below
        # Started, the call not begun yet, a coroutine function's not spawned:
        # a cancel or the worker's stop then ends the job here
        self._unbegun: set[int] = set()
        self._left = 0  # started, not reported yet
        self._closed = False
        self._error: BaseException | None = None  # what the end carries
        self._sent = False  # the end, on _ended

    def start(self, job: Job) -> None:
        """Start *job* as a task; one the runtime refuses fails with why."""
        jid, fn, args, own = job
        if _async_callable(fn):  # A policy's lane, not the function's
            self._start_followed(job)
            return
        with self._lock:
            self._left += 1
            self._unbegun.add(jid)
        try:
            task = self._running.spawn(jid, self._call, (jid, fn, args), own)
        except Exception as e:
            self._drop(jid, e)
            return
        if task is None:
            self._drop(jid, StoppedError(f"job {jid} was cancelled"))

    def drop(self, jid: int) -> bool:
        """End job *jid*, cancelled or killed, as cancelled if its call has not
        begun, which it then never does; False if it has, or if *jid* is not a
        sync job here."""
        return self._drop(jid, StoppedError(f"job {jid} was cancelled"))

    def close(self, error: BaseException | None) -> None:
        """No job comes after: once none is left, the end is sent, with
        *error*. With an *error*, the jobs not begun end as stopped."""
        if error is not None:
            self._stop_unbegun()
        with self._lock:
            if self._closed:
                return
            self._closed, self._error = True, error
        self._settle()

    def _stop_unbegun(self) -> None:
        """End the jobs not begun as stopped: their calls never begin."""
        with self._lock:
            unbegun = list(self._unbegun)
        for jid in unbegun:
            self._drop(jid, StoppedError(f"job {jid} was stopped"))

    def _start_followed(self, job: Job) -> None:
        """Start *job*, a coroutine function's, through a follower on the
        loop, which runs it as itself and reports its outcome."""
        jid = job[0]
        with self._lock:
            self._left += 1
            self._unbegun.add(jid)
        try:
            me = this_task()
            me.spawn(self._follow, *job, token=me.token)
        except Exception as e:
            self._drop(jid, e)

    @uninterrupted
    async def _follow(
        self, jid: int, fn: Callable[..., Any], args: tuple[Any, ...], own: str | None
    ) -> None:
        """Job *jid*'s follower, on the loop: run it and report its outcome,
        unless the job was dropped before."""
        if not self._claim(jid):
            return
        try:
            await _run_job((jid, fn, args, own), self._events, self._running)
        finally:  # Its own cancel too: the job is counted as ended
            self._reported()

    def _call(self, jid: int, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        """Job *jid*'s task, on its thread: call it and report the outcome,
        unless it was dropped before."""
        if not self._claim(jid):
            return
        if this_task().token.is_set():  # Stopped before its call began
            self._done(jid, None, StoppedError(f"job {jid} was stopped"))
            return
        try:
            result, error = fn(*args), None
        except BaseException as e:  # The job's outcome, not this thread's
            result, error = None, e
        self._done(jid, result, error)

    def _claim(self, jid: int) -> bool:
        """Take job *jid* as begun; False if it was, or was dropped, before."""
        with self._lock:
            if jid not in self._unbegun:
                return False
            self._unbegun.discard(jid)
            return True

    def _drop(self, jid: int, error: BaseException) -> bool:
        """Report job *jid* ended with *error*, if its call has not begun."""
        if not self._claim(jid):
            return False
        self._done(jid, None, error)
        return True

    def _done(self, jid: int, result: Any, error: BaseException | None) -> None:
        """Report job *jid*'s outcome, once per job."""
        self._running.finish(jid)
        try:
            # In an empty context, no task's: in a stopped job's, its stop
            # would end the send
            contextvars.Context().run(_report, self._events, jid, result, error)
        finally:
            self._reported()

    def _reported(self) -> None:
        """One job fewer is left; the end is sent once none is."""
        with self._lock:
            self._left -= 1
        self._settle()

    def _settle(self) -> None:
        """Send the end, once, if closed with no job left."""
        with self._lock:
            if not self._closed or self._left or self._sent:
                return
            self._sent = True
            end = TaskDone(_SYNC_END_ID, "sync-jobs", None, self._error)
        contextvars.Context().run(self._ended.send, end)


def work(
    wid: int,
    async_lane: Chan[Job],
    control: Chan[Control],
    events: Chan[Any],
    async_slots: int,
    hooks: Hooks,
    dedicated: bool,
) -> None:
    """Run a worker process: sync jobs start as *control* brings them, and
    *async_slots* runners take the async ones from *async_lane*, until it is
    closed with no job left, or stopped; *hooks* is called before the first
    job and after the last."""
    me = this_task()
    worker = WorkerInfo(wid, dedicated, stopping=False)
    # Before the runners and the control thread start: each copies this
    # task's context, and a job its starter's, so what the setup sets there is
    # every job's
    hooks.on_worker_setup(worker)
    # A runner's failure raises here with other jobs still running: no
    # shutdown call then, as for a killed worker
    stopped = _serve(me, wid, async_lane, control, events, async_slots)
    # Closed, the worker ends without the stop: async runners that drained
    # their lane, and the sync jobs once none is left. The stop may be set by
    # then: the token tells, as the call starts
    stopping = stopped is not None or me.token.is_set()
    ending = dataclasses.replace(worker, stopping=stopping)
    _shut_down(hooks, ending, me.lg)
    if stopped is not None:
        raise stopped


def _serve(
    me: TaskContext,
    wid: int,
    async_lane: Chan[Job],
    control: Chan[Control],
    events: Chan[Any],
    async_slots: int,
) -> StoppedError | None:
    """Start the runners and the control thread, report ready, and wait until
    every runner and the sync jobs have ended; the worker's stop, if that
    ended them."""
    running = _Running(me, events, f"worker-{wid}")
    # Each runner's end, and the sync jobs' one
    ended: Chan[TaskDone] = Chan(None, process=False)
    sync = _SyncJobs(running, events, ended)
    # Each with the worker's token: its stop is theirs
    for _ in range(async_slots):
        me.spawn(_run_async, async_lane, events, running, token=me.token, done=ended)
    # Its end comes on *ended* too, even if its stop came before its call
    controller = me.spawn(_control, control, running, sync, token=me.token, done=ended)
    events.send((READY, wid))
    # The async runners' ends, and the sync jobs' one
    return _wait_for(ended, async_slots + 1, me.token, controller.id, sync)


def _shut_down(hooks: Hooks, worker: WorkerInfo, lg: Logger) -> None:
    """Call on_worker_shutdown(); an error is logged, not raised."""
    try:
        hooks.on_worker_shutdown(worker)
    except Exception as e:
        lg.warning(
            "worker shutdown hook failed", extra={"worker": worker.id, "exception": e}
        )


def _wait_for(
    ended: Chan[TaskDone],
    runners: int,
    token: StopToken,
    control_id: int,
    sync: _SyncJobs,
) -> StoppedError | None:
    """Wait for *runners* ends on *ended*, the sync jobs' among them; raise the
    first failure at once, the control task's too. The end of the control
    task, *control_id*, is not counted: ended otherwise, it closes *sync*.
    Returns the worker's StoppedError if its stop ended them."""
    stopped: StoppedError | None = None
    left = runners
    while left:
        # Received in an empty context, no task's: in this task's, its stop
        # would end the receive
        end = contextvars.Context().run(ended.recv)
        error = end.error
        if error is not None and not _is_stop(error, token):
            raise error
        if end.task_id == control_id:
            sync.close(error or RuntimeError("the control Chan was closed"))
            continue
        left -= 1
        if isinstance(error, StoppedError):  # The worker's stop, raised otherwise
            stopped = stopped or error
    return stopped


def _is_stop(error: BaseException, token: StopToken) -> bool:
    """True if *error* is the worker's own stop, not a failure."""
    return isinstance(error, StoppedError) and token.is_set()


@uninterrupted
async def _run_async(lane: Chan[Job], events: Chan[Any], running: _Running) -> None:
    """An async runner, on the worker's loop: run each job from *lane* as a
    task and report its outcome."""
    async for job in lane:
        await _run_job(job, events, running)


async def _run_job(job: Job, events: Chan[Any], running: _Running) -> None:
    """Spawn *job*'s call as a task, await it and report its outcome, or that
    it was lost: its call runs on then, its outcome reported if it ends."""
    jid = job[0]
    try:
        task = running.spawn(*job)
    except Exception as e:  # The runtime refused it
        await _areport(events, jid, None, e)
        return
    if task is None:
        await _areport(events, jid, None, StoppedError(f"job {jid} was cancelled"))
        return
    running.follow(jid, task)
    try:
        result, error = await _outcome_of(task)
    finally:
        running.finish(jid)
    if task.lost:
        await events.asend((LOST, jid))
    else:
        await _areport(events, jid, result, error)


async def _outcome_of(task: Task) -> tuple[Any, BaseException | None]:
    """Await *task*: its result, or its error; the awaiting task's own cancel
    raises."""
    try:
        return await task, None
    except asyncio.CancelledError as e:
        if _cancelling():
            raise  # The awaiting task's own cancel: the worker is stopping
        return None, e  # The job's own, never asked to cancel
    except BaseException as e:
        return None, e


def _cancelling() -> bool:
    """True if the running asyncio task was itself asked to cancel."""
    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0


def _control(control: Chan[Control], running: _Running, sync: _SyncJobs) -> None:
    """The control thread: start each sync job the scheduler sends, and cancel
    or hard-stop the jobs it asks to, until the worker ends. Its end, whatever
    it is, is the worker's main thread's to act on (_wait_for())."""
    for kind, what in control:
        if kind == JOB:
            sync.start(what)
        elif kind == CLOSE:
            sync.close(None)
        elif kind not in (CANCEL, KILL):
            raise ValueError(f"unknown control message {kind!r}")
        elif not sync.drop(what):  # A sync job not begun ends there
            (running.kill if kind == KILL else running.cancel)(what)


def _report(
    events: Chan[Any], jid: int, result: Any, error: BaseException | None
) -> None:
    """Send job *jid*'s outcome to the scheduling process."""
    try:
        events.send((DONE, jid, result, _noted(error)))
    except Exception as e:  # The result or the error does not pickle
        events.send((DONE, jid, None, _unpicklable(jid, e)))


async def _areport(
    events: Chan[Any], jid: int, result: Any, error: BaseException | None
) -> None:
    """_report() from the worker's loop."""
    try:
        await events.asend((DONE, jid, result, _noted(error)))
    except Exception as e:
        await events.asend((DONE, jid, None, _unpicklable(jid, e)))


def _noted(error: BaseException | None) -> BaseException | None:
    """*error* with the worker's traceback added as a note."""
    if error is not None and error.__traceback__ is not None:
        tb = "".join(traceback.format_exception(error))
        error.add_note(f"in the worker:\n{tb}")
    return error


def _unpicklable(jid: int, e: Exception) -> RuntimeError:
    return RuntimeError(f"job {jid} ended unpicklable: {e!r}")
