# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's worker, from both sides.

In the scheduling process: _Job and _Worker, a job and a worker process as
the Scheduler holds them, on its runtime's loop.

In the worker process: work(), a process task taking jobs from its own lanes,
each job a task on the worker's own runtime, its outcome sent back to the
scheduling process. Nothing from work() down touches the scheduler's state."""

from __future__ import annotations

import asyncio
import threading
import traceback
from collections.abc import Callable
from typing import Any

from ..chan import Chan
from ..core.task import Task, this_task
from ..errors import StoppedError
from .policy import Lane, WorkerLoad

# A job as a lane carries it: its id, the function and its arguments
Job = tuple[int, Callable[..., Any], tuple[Any, ...]]

# What a worker sends the scheduling process
READY = "ready"  # (READY, worker id): it takes jobs from now on
DONE = "done"  # (DONE, job id, result, error)
CANCEL = "cancel"  # on its control Chan: (CANCEL, job id)


# -- in the scheduling process ------------------------------------------------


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
        """Close its lanes: it takes no more jobs, drains those it has, then
        exits. Its control stays open: a job it still runs can be cancelled
        until it has ended."""
        for lane in self.lanes.values():
            lane.close()


# -- in the worker process ----------------------------------------------------


class _Running:
    """The jobs a worker runs, by id, for its control loop to cancel; and the
    ids cancelled before their job was taken. Shared by the worker's runner
    threads, its loop and its control loop."""

    def __init__(self, lg_suffix: str) -> None:
        self._lg_suffix = lg_suffix  # each job logs as its worker does
        self._lock = threading.Lock()  # guards everything below
        self._tasks: dict[int, Task] = {}
        self._cancelled: set[int] = set()

    def start(self, job: Job) -> Task | None:
        """Spawn *job* as a task of the calling runner's, and keep it; None if
        it was cancelled before."""
        jid, fn, args = job
        spawner = this_task()
        with self._lock:
            if jid in self._cancelled:
                self._cancelled.discard(jid)
                return None
            task = self._tasks[jid] = spawner.spawn(
                fn, *args, name=f"job-{jid}", derive_lg=self._lg_suffix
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

    def cancel_all(self) -> None:
        """Cancel every job running: the worker was told to stop. A function
        on the loop gets its cancel, which any await of its sees; one on a
        thread has its token, stopped with the worker's."""
        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()


def work(
    wid: int,
    lanes: tuple[Chan[Job], Chan[Job]],
    control: Chan[tuple[str, int]],
    events: Chan[Any],
    slots: tuple[int, int],
) -> None:
    """The worker process's call: *slots* runners per lane (sync, async), each
    taking one job at a time from that lane, and a control loop; then ready.
    Returns once the scheduler has closed both lanes and their runners have
    drained them. Stopped, it cancels its running jobs, and ends once every
    runner has: each job has ended by then, and its outcome is sent."""
    me = this_task()
    running = _Running(f"worker-{wid}")
    sync_lane, async_lane = lanes
    runners = [me.spawn(_run_sync, sync_lane, events, running) for _ in range(slots[0])]
    runners += [
        me.spawn(_run_async, async_lane, events, running) for _ in range(slots[1])
    ]
    me.spawn(_control, control, running)
    me.token._on_stop(running.cancel_all)
    events.send((READY, wid))
    _wait_for(runners)


def _wait_for(runners: list[Task]) -> None:
    """Wait for every runner, whatever each ends with. A stopped worker's idle
    runners end at once; leaving with the first of them would end the worker,
    and its runtime's stop the jobs still running, before their outcomes are
    sent.

    Raises:
        Exception: What the first runner to fail ended with, StoppedError for
            one the worker's stop ended.
    """
    errors: list[Exception] = []
    for runner in runners:
        try:
            runner.wait()
        except Exception as e:
            errors.append(e)
    if errors:
        raise errors[0]


def _run_sync(lane: Chan[Job], events: Chan[Any], running: _Running) -> None:
    """A sync runner, on a thread: job after job from *lane* until it is
    closed and drained, each a task of its own, waited for here. A job the
    worker's runtime refuses to spawn fails with why; the runner goes on."""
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
    """True if the running asyncio task was asked to cancel: a CancelledError
    it sees is its own, not one the task it awaited raised."""
    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0


def _control(control: Chan[tuple[str, int]], running: _Running) -> None:
    """Cancel the jobs the scheduler asks to, until the worker ends: its stop
    ends the wait on *control*, which the scheduler never closes."""
    for kind, jid in control:
        if kind == CANCEL:
            running.cancel(jid)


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
    """*error* with the worker's traceback as a note, which survives the trip
    back as a pickled traceback does not."""
    if error is not None and error.__traceback__ is not None:
        tb = "".join(traceback.format_exception(error))
        error.add_note(f"in the worker:\n{tb}")
    return error


def _unpicklable(jid: int, e: Exception) -> RuntimeError:
    return RuntimeError(f"job {jid} ended unpicklable: {e!r}")
