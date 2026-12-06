# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's worker, from both sides.

In the scheduling process: _Job and _Worker, a job and a worker process as
the Scheduler holds them. In the worker process: work(), a process task that
runs the jobs from its lanes and sends each outcome back."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import threading
import traceback
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..chan import Chan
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
        an async one on the lane."""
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

    def __init__(self, lg_suffix: str) -> None:
        # Each job logs as its worker does, or under its own suffix below it
        self._lg_suffix = lg_suffix
        self._lock = threading.Lock()  # guards everything below
        self._tasks: dict[int, Task] = {}
        self._cancelled: set[int] = set()

    def start(self, job: Job) -> Task | None:
        """Spawn *job* as a task and keep it; None if it was cancelled before."""
        jid, fn, args, own = job
        suffix = self._lg_suffix if own is None else f"{self._lg_suffix}/{own}"
        spawner = this_task()
        with self._lock:
            if jid in self._cancelled:
                self._cancelled.discard(jid)
                return None
            task = self._tasks[jid] = spawner.spawn(
                fn, *args, name=f"job-{jid}", derive_lg=suffix
            )
            return task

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
    reports its own outcome from its thread. Nothing waits for one."""

    def __init__(
        self, running: _Running, events: Chan[Any], ended: Chan[TaskDone]
    ) -> None:
        self._running = running
        self._events = events
        self._ended = ended  # gets one end, once closed with no job left
        self._lock = threading.Lock()  # guards everything below
        self._unbegun: set[int] = set()  # started, the call not begun yet
        self._left = 0  # started, not reported yet
        self._closed = False
        self._error: BaseException | None = None  # what the end carries
        self._sent = False  # the end, on _ended

    def start(self, job: Job) -> None:
        """Start *job* as a task; one the runtime refuses fails with why."""
        jid, fn, args, own = job
        with self._lock:
            self._left += 1
            self._unbegun.add(jid)
        try:
            task = self._running.start((jid, self._call, (jid, fn, args), own))
        except Exception as e:
            self._drop(jid, e)
            return
        if task is None:
            self._drop(jid, StoppedError(f"job {jid} was cancelled"))

    def drop(self, jid: int) -> bool:
        """End job *jid* as cancelled if its call has not begun, which it then
        never does; False if it has, or if *jid* is not a sync job here."""
        return self._drop(jid, StoppedError(f"job {jid} was cancelled"))

    def close(self, error: BaseException | None) -> None:
        """No job comes after: once none is left, the end is sent, with
        *error*. With an *error*, the jobs not begun end as stopped."""
        with self._lock:
            unbegun = list(self._unbegun) if error is not None else []
        for jid in unbegun:
            self._drop(jid, StoppedError(f"job {jid} was stopped"))
        with self._lock:
            if self._closed:
                return
            self._closed, self._error = True, error
        self._settle()

    def _call(self, jid: int, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        """Job *jid*'s task, on its thread: call it and report the outcome,
        unless it was dropped before."""
        with self._lock:
            if jid not in self._unbegun:
                return
            self._unbegun.discard(jid)
        try:
            result, error = fn(*args), None
        except BaseException as e:  # The job's outcome, not this thread's
            result, error = None, e
        self._done(jid, result, error)

    def _drop(self, jid: int, error: BaseException) -> bool:
        """Report job *jid* ended with *error*, if its call has not begun."""
        with self._lock:
            if jid not in self._unbegun:
                return False
            self._unbegun.discard(jid)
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
            with self._lock:
                self._left -= 1
            self._settle()

    def _settle(self) -> None:
        """Send the end, once, if closed with no job left."""
        with self._lock:
            if not self._closed or self._left or self._sent:
                return
            self._sent = True
            end = TaskDone(0, "sync-jobs", None, self._error)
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
    # Runners that drained closed lanes end without the stop, which may be
    # set by then: the token tells, as the call starts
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
    running = _Running(f"worker-{wid}")
    # Each runner's end, and the sync jobs' one
    ended: Chan[TaskDone] = Chan(None, process=False)
    sync = _SyncJobs(running, events, ended)
    for _ in range(async_slots):
        me.spawn(_run_async, async_lane, events, running, done=ended)
    # Its end comes on *ended* too, even if its stop came before its call
    controller = me.spawn(_control, control, running, sync, done=ended)
    events.send((READY, wid))
    return _wait_for(ended, async_slots + 1, me.token, (controller.id, sync))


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
    control: tuple[int, _SyncJobs],
) -> StoppedError | None:
    """Wait for *runners* ends on *ended*, the sync jobs' among them; raise the
    first failure at once. The end of the control task, id and sync jobs in
    *control*, is not counted: it closes the sync jobs with its error.
    Returns the worker's StoppedError if its stop ended them."""
    control_id, sync = control
    stopped: StoppedError | None = None
    left = runners
    while left:
        # Received in an empty context, no task's: in this task's, its stop
        # would end the receive
        end = contextvars.Context().run(ended.recv)
        if end.task_id == control_id:
            sync.close(end.error or RuntimeError("the control Chan was closed"))
            continue
        left -= 1
        error = end.error
        if isinstance(error, StoppedError) and token.is_set():
            stopped = stopped or error
        elif error is not None:
            raise error
    return stopped


@uninterrupted
async def _run_async(lane: Chan[Job], events: Chan[Any], running: _Running) -> None:
    """An async runner, on the worker's loop: run each job from *lane* as a
    task and report its outcome."""
    async for job in lane:
        jid = job[0]
        try:
            task = running.start(job)
        except Exception as e:
            await _areport(events, jid, None, e)
            continue
        if task is None:
            await _areport(events, jid, None, StoppedError(f"job {jid} was cancelled"))
            continue
        error: BaseException | None
        try:
            result, error = await task, None
        except asyncio.CancelledError as e:
            if _cancelling():
                raise  # This runner's own cancel: the worker is stopping
            result, error = None, e  # The job's own, never asked to cancel
        except BaseException as e:
            result, error = None, e
        finally:
            running.finish(jid)
        await _areport(events, jid, result, error)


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
