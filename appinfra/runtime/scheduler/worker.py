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
CANCEL = "cancel"  # on its control Chan: (CANCEL, job id)
KILL = "kill"  # on its control Chan: (KILL, job id), the job's hard stop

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
        """Close its lanes: it drains the jobs it has, then exits."""
        for lane in self.lanes.values():
            lane.close()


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


def work(
    wid: int,
    lanes: tuple[Chan[Job], Chan[Job]],
    control: Chan[tuple[str, int]],
    events: Chan[Any],
    slots: tuple[int, int],
    hooks: Hooks,
    dedicated: bool,
) -> None:
    """Run a worker process: *slots* runners per lane (sync, async) take jobs
    until both lanes are closed and drained, or the worker is stopped; *hooks*
    is called before the first job and after the last."""
    me = this_task()
    worker = WorkerInfo(wid, dedicated, stopping=False)
    # Before the runners start: each copies this task's context, and a job its
    # runner's, so what the setup sets there is every job's
    hooks.on_worker_setup(worker)
    # A runner's failure raises here with other jobs still running: no
    # shutdown call then, as for a killed worker
    stopped = _serve(me, wid, lanes, control, events, slots)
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
    lanes: tuple[Chan[Job], Chan[Job]],
    control: Chan[tuple[str, int]],
    events: Chan[Any],
    slots: tuple[int, int],
) -> StoppedError | None:
    """Start the runners, report ready, and wait until every runner has
    ended; the worker's stop, if that ended them."""
    running = _Running(f"worker-{wid}")
    sync_lane, async_lane = lanes
    ended: Chan[TaskDone] = Chan(None, process=False)  # each runner's end
    for _ in range(slots[0]):
        me.spawn(_run_sync, sync_lane, events, running, done=ended)
    for _ in range(slots[1]):
        me.spawn(_run_async, async_lane, events, running, done=ended)
    me.spawn(_control, control, running)
    events.send((READY, wid))
    return _wait_for(ended, sum(slots), me.token)


def _shut_down(hooks: Hooks, worker: WorkerInfo, lg: Logger) -> None:
    """Call on_worker_shutdown(); an error is logged, not raised."""
    try:
        hooks.on_worker_shutdown(worker)
    except Exception as e:
        lg.warning(
            "worker shutdown hook failed", extra={"worker": worker.id, "exception": e}
        )


def _wait_for(
    ended: Chan[TaskDone], runners: int, token: StopToken
) -> StoppedError | None:
    """Wait for *runners* ends on *ended*; raise the first failure at once.
    Returns the worker's StoppedError if its stop ended them."""
    stopped: StoppedError | None = None
    for _ in range(runners):
        # Received in an empty context, no task's: in this task's, its stop
        # would end the receive
        error = contextvars.Context().run(ended.recv).error
        if isinstance(error, StoppedError) and token.is_set():
            stopped = stopped or error
        elif error is not None:
            raise error
    return stopped


def _run_sync(lane: Chan[Job], events: Chan[Any], running: _Running) -> None:
    """A sync runner: run each job from *lane* as a task and report its outcome."""
    for job in lane:
        jid = job[0]
        try:
            task = running.start(job)
        except Exception as e:
            _report(events, jid, None, e)
            continue
        if task is None:
            _report(events, jid, None, StoppedError(f"job {jid} was cancelled"))
            continue
        try:
            result, error = task.wait(), None
        except BaseException as e:  # The job's outcome, not this thread's
            result, error = None, e
        finally:
            running.finish(jid)
        _report(events, jid, result, error)


@uninterrupted
async def _run_async(lane: Chan[Job], events: Chan[Any], running: _Running) -> None:
    """An async runner, on the worker's loop: as _run_sync(), awaiting."""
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


def _control(control: Chan[tuple[str, int]], running: _Running) -> None:
    """Cancel or hard-stop the jobs the scheduler asks to, until the worker ends."""
    for kind, jid in control:
        if kind == CANCEL:
            running.cancel(jid)
        elif kind == KILL:
            running.kill(jid)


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
