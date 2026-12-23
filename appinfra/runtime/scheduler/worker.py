# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's worker: what runs in the worker process.

work() is a process task that runs the sync jobs its control Chan brings and
the async jobs from its lane, and sends each outcome back. Also here: what
it and the scheduling process send each other."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..chan import Chan, ClosedError
from ..chan.chan import Pickled, unpickled
from ..chan.link import describe
from ..chan.stop import StopSignal
from ..chan.waits import watched_by
from ..core.cancel.timeout import TimeoutContext
from ..core.child import Asker, _asking_as, _InChildRuntime
from ..core.ends import _late, add_trace, log_unnoted, not_sent, trace_of
from ..core.sent import InScope
from ..core.task import Target, Task, TaskContext, TaskDone, this_task
from ..core.uninterrupted import uninterrupted
from ..errors import StoppedError
from .slot import Slot


@dataclass(slots=True)
class Job:
    """A job as it is sent to its worker."""

    id: int
    call: Pickled  # its function and arguments, taken as it starts
    coroutine: bool  # its function's call makes one, or an async generator
    lg_suffix: str | None  # its logger's, below its worker's
    name: str | None  # its Task's, which its call in the worker has too
    task_id: int  # its Task's, which its call's this_task() has too
    scope: InScope | None  # its Task's, if in one

    def asker(self, in_none: Asker) -> Asker:
        """As what its call asks the main runtime for what it spawns: its Task,
        or *in_none* if that is in no Scope."""
        return in_none if self.scope is None else Asker(self.task_id, self.scope)

    def take_call(self) -> Pickled:
        """Its call, no longer held here: a Chan in its arguments is released
        once the function lets go of it, not once the job ends."""
        call, self.call = self.call, _NO_CALL
        return call


# A job's call once taken, or kept by a settled job's handle
_NO_CALL = Pickled(b"", ())


# What a worker sends the scheduling process
READY = "ready"  # (READY, worker id): it takes jobs from now on
DONE = "done"  # (DONE, job id, result, error)
# (LOST, job id): the job was lost, and its call runs on. Also sent in the
# scheduling process, as the job's Task there is lost
LOST = "lost"
# (WAITS, job id, True): the job waits for a task it spawned, or one in a Scope
# it made, and needs no slot meanwhile; False: it no longer does
WAITS = "waits"

# What the scheduling process sends a worker on its control Chan, each with
# what it is about. An async job comes on the worker's lane instead, to its
# runners on the loop
Control = tuple[str, Any]
JOB = "job"  # (JOB, job): a sync job to start
CANCEL = "cancel"  # (CANCEL, (job id, the cancel: _Task.cancel_to_send()))
KILL = "kill"  # (KILL, job id), the job's hard stop
# (FORGET, job id): the job, told to stop, has ended; a CANCEL or KILL of it
# that came after its end is dropped
FORGET = "forget"
CLOSE = "close"  # (CLOSE, None): no sync job comes after

# The task id the sync jobs' end carries among the runners' ends: no task's,
# as task ids start at 1
_SYNC_END_ID = 0


def _runtime() -> _InChildRuntime:
    """The worker's runtime, from a task of the worker's own."""
    on = this_task()._binding
    assert isinstance(on, _InChildRuntime)
    return on


def _not_told(job: Job) -> Chan[None] | None:
    """What to wait on before *job* is spawned, if anything: it may outrun
    what the main runtime tells this worker of it, on another link."""
    scope = job.scope
    return None if scope is None else _runtime().not_told(job.task_id, scope)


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
        self, job: Job, fn: Callable[..., Any], args: tuple[Any, ...]
    ) -> Task | None:
        """Spawn *job* as a task calling *fn* with *args*, and keep it; None if
        it was cancelled before."""
        own, suffix = job.lg_suffix, self._lg_suffix
        suffix = suffix if own is None else f"{suffix}/{own}"
        on = _runtime()
        # A job in a Scope made in this worker is in it here too: so is what it
        # spawns, which the main runtime does not tell this worker of
        through = on.binding_of(job.task_id)
        call = (through, fn, args, job.name, None, Target.LOCAL, suffix)
        in_none = on.job_asker()  # also for the threads of a job in a Scope
        # The spawn under the lock: a cancel landing between the check and the
        # record would miss the job. A LOCAL spawn waits for nothing
        with self._lock:
            if job.id in self._cancelled:
                self._cancelled.discard(job.id)
                return None
            with watched_by(Slot(functools.partial(self._waits, job.id))):
                # Its this_task() names its Task: a worker-side id would name
                # none. The runtime here holds it by an id of its own, as the
                # Task's may be that of a handle held here: a sub-job's.
                # In no Scope, it still asks: a worker of the runtime's spawner
                # is stopped only once every task the main runtime holds has
                # ended. Under any other Scheduler too: a job runs alike in all
                asker = job.asker(in_none)
                task = on._spawn_known(asker, *call, context_id=job.task_id)
            self._tasks[job.id] = task
            return task

    def take_cancel(self, jid: int) -> bool:
        """Take job *jid*'s cancel, recorded before it was spawned: True if
        there was one; it is never spawned."""
        with self._lock:
            if jid not in self._cancelled:
                return False
            self._cancelled.discard(jid)
            return True

    def _waits(self, jid: int, waits: bool) -> None:
        """Tell the scheduler that job *jid* waits for a task it spawned, or
        one in a Scope it made, or no longer does; from any thread, without
        waiting."""
        with contextlib.suppress(ClosedError):  # the scheduler has gone
            self._events.post((WAITS, jid, waits))

    def follow(self, jid: int, task: Task) -> None:
        """Report how job *jid*'s *task* ended after all, should it be lost."""
        task._when_returned(functools.partial(self._returned, jid, task))

    def _returned(self, jid: int, task: Task) -> None:
        """Job *jid*'s call has ended, on its thread or the loop."""
        if task.lost:
            end = _late(task._t)
            report = (_areport, self._events, jid, end.result, end.error)
            ending = contextlib.suppress(RuntimeError)  # the worker is
            # As a task of the worker's, not the job's: this must not wait for
            # the send
            with watched_by(None), _asking_as(None), ending:
                self._me.spawn(*report, target=Target.LOCAL)

    def finish(self, jid: int) -> None:
        with self._lock:
            self._tasks.pop(jid, None)

    def cancel(self, jid: int, ctx: TimeoutContext | None) -> None:
        """Cancel job *jid* as *ctx*, the default if None: now if it runs,
        else as it is taken, when it never runs."""
        with self._lock:
            task = self._tasks.get(jid)
            if task is None:
                self._cancelled.add(jid)
                return
        if ctx is None:
            task.cancel()
        else:
            task._cancel_as(ctx)

    def kill(self, jid: int) -> None:
        """Hard-stop job *jid* if it runs; one not taken yet never runs."""
        with self._lock:
            task = self._tasks.get(jid)
            if task is None:
                self._cancelled.add(jid)
                return
        task.kill()

    def forget(self, jid: int) -> None:
        """Job *jid* has ended: drop a stop of it kept as if not taken yet."""
        with self._lock:
            self._cancelled.discard(jid)


class _SyncJobs:
    """A worker's sync jobs: each a task started on the control thread, or, if
    the worker may not have been told of it yet, by a task that waits for that;
    it reports its own outcome from its thread. A coroutine function's is
    spawned on the loop by a follower, which awaits it and reports. No thread
    waits for one to end."""

    def __init__(
        self, running: _Running, events: Chan[Any], ended: Chan[TaskDone]
    ) -> None:
        self._running = running
        self._events = events
        self._ended = ended  # gets one end, once closed with no job left
        self._lock = threading.Lock()  # guards everything below
        # Started, the call not begun yet; not spawned either, if a coroutine
        # function's or one the worker is not told of yet: a cancel or the
        # worker's stop then ends the job here
        self._unbegun: set[int] = set()
        self._left = 0  # started, not reported yet
        self._closed = False
        self._error: BaseException | None = None  # what the end carries
        self._sent = False  # the end, on _ended

    def start(self, job: Job) -> None:
        """Start *job* as a task; one the runtime refuses fails with why."""
        jid = job.id
        if job.coroutine:  # A policy's lane, not the function's
            self._start_followed(job)
            return
        with self._lock:
            self._left += 1
            self._unbegun.add(jid)
        try:
            if (told := _not_told(job)) is None:
                self._spawn(job)
            else:  # not waited for here: the other jobs' cancels come here too
                this_task().spawn(self._spawn_told, job, told, target=Target.LOCAL)
        except Exception as e:
            self._drop(jid, e)

    def _spawn_told(self, job: Job, told: Chan[None]) -> None:
        """A task of the worker's: spawn *job* once *told* has a value."""
        try:
            told.recv(stop=this_task().stop)
            self._spawn(job)
        except Exception as e:
            self._drop(job.id, e)

    def _spawn(self, job: Job) -> None:
        """Spawn *job*'s task, or report the job as cancelled before."""
        if self._running.spawn(job, self._call, (job,)) is None:
            self._drop(job.id, StoppedError("the task was cancelled"))

    def drop(self, jid: int) -> bool:
        """End job *jid*, cancelled or killed, as cancelled if its call has not
        begun, which it then never does; False if it has, or if *jid* is not a
        sync job here."""
        return self._drop(jid, StoppedError("the task was cancelled"))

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
            self._drop(jid, StoppedError("the task was stopped"))

    def _start_followed(self, job: Job) -> None:
        """Start *job*, a coroutine function's, through a follower on the
        loop, which runs it as itself and reports its outcome."""
        jid = job.id
        with self._lock:
            self._left += 1
            self._unbegun.add(jid)
        try:
            this_task().spawn(self._follow, job, target=Target.LOCAL)
        except Exception as e:
            self._drop(jid, e)

    @uninterrupted
    async def _follow(self, job: Job) -> None:
        """*job*'s follower, on the loop: run it and report its outcome,
        unless the job was dropped before."""
        if not self._claim(job.id):
            return
        try:
            await _run_job(job, self._events, self._running)
        finally:  # Its own cancel too: the job is counted as ended
            self._reported()

    def _call(self, job: Job) -> None:
        """*job*'s task, on its thread: restore its call, make it and report
        the outcome, unless it was dropped before."""
        jid = job.id
        if not self._claim(jid):
            self._running.finish(jid)  # dropped, maybe before its spawn kept it
            return
        if this_task().stop.is_set():  # Stopped before its call began
            self._done(jid, None, StoppedError("the task was stopped"))
            return
        try:  # A call that does not restore fails as the call would
            fn, args = unpickled(job.take_call())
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
            _report(self._events, jid, result, error)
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
        self._ended.send(end)


def work(
    wid: int,
    async_lane: Chan[Job],
    control: Chan[Control],
    events: Chan[Any],
    async_slots: int,
) -> None:
    """Run a worker process: sync jobs start as *control* brings them, and
    runners, *async_slots* at first, take the async ones from *async_lane*,
    until it is closed with no job left, or stopped."""
    # A runner's failure raises here with other jobs still running
    stopped = _serve(this_task(), wid, async_lane, control, events, async_slots)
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
    runners = _Runners(me, async_lane, events, running, ended)
    runners.start(async_slots)
    # Its end comes on *ended* too, even if its stop came before its call
    controller = me.spawn(
        _control, control, running, sync, done=ended, target=Target.LOCAL
    )
    events.send((READY, wid))
    return _wait_for(ended, runners, me.stop, controller.id, sync)


def _wait_for(
    ended: Chan[TaskDone],
    runners: _Runners,
    stop: StopSignal,
    control_id: int,
    sync: _SyncJobs,
) -> StoppedError | None:
    """Wait for the ends of *runners* on *ended*, and the sync jobs' one; raise
    the first failure at once, the control task's too. The end of the control
    task, *control_id*, is not counted: ended otherwise, it closes *sync*.
    Returns the worker's StoppedError if its stop ended them."""
    stopped: StoppedError | None = None
    over = 0
    # A runner is counted before the one that adds it can end
    while over < runners.count + 1:
        end = ended.recv()  # through the worker's stop: each end still comes
        error = end.error
        if error is not None and not _is_stop(error, stop):
            raise error
        if end.task_id == control_id:
            sync.close(error or RuntimeError("the control Chan was closed"))
            continue
        over += 1
        if isinstance(error, StoppedError):  # The worker's stop, raised otherwise
            stopped = stopped or error
    return stopped


def _is_stop(error: BaseException, stop: StopSignal) -> bool:
    """True if *error* is the worker's own stop, not a failure."""
    return isinstance(error, StoppedError) and stop.is_set()


class _Runners:
    """A worker's async runners, on its loop: each runs the jobs it takes from
    the lane, one at a time. One is added whenever none is left to take a job:
    a job that waits for a task it spawned, or one in a Scope it made, has a
    runner, and no slot."""

    def __init__(
        self,
        me: TaskContext,
        lane: Chan[Job],
        events: Chan[Any],
        running: _Running,
        ended: Chan[TaskDone],
    ) -> None:
        """Runners spawned by *me*, whose ends come on *ended*."""
        self._me = me
        self._lane = lane
        self._events = events
        self._running = running
        self._ended = ended
        self.count = 0  # runners spawned so far
        self._idle = 0  # those that run no job; the loop's alone, once started

    def start(self, count: int) -> None:
        """Spawn *count* runners."""
        for _ in range(count):
            self._add()

    def _add(self) -> None:
        self.count += 1
        self._idle += 1
        self._me.spawn(self._run, done=self._ended, target=Target.LOCAL)

    @uninterrupted
    async def _run(self) -> None:
        """Run each job from the lane as a task and report its outcome, until
        the lane is closed or the worker's stop ends the wait for a job, with
        StoppedError."""
        stop = this_task().stop
        while True:
            try:
                job = await self._lane.arecv(stop=stop)
            except ClosedError:
                return
            self._idle -= 1
            if not self._idle:
                self._add()
            await _run_job(job, self._events, self._running)
            self._idle += 1


async def _run_job(job: Job, events: Chan[Any], running: _Running) -> None:
    """Spawn *job*'s call as a task, await it and report its outcome, or that
    it was lost: its call runs on then, its outcome reported if it ends."""
    jid = job.id
    try:
        fn, args = unpickled(job.take_call())
    # Whatever the caller's pickle code raises is the job's failure, as on the
    # sync lane: the worker serves on. No await here: no cancel lands in it
    except BaseException as e:
        cancelled = StoppedError("the task was cancelled")
        await _areport(events, jid, None, cancelled if running.take_cancel(jid) else e)
        return
    try:
        if (told := _not_told(job)) is not None:
            await told.arecv()
        task = running.spawn(job, fn, args)
    except Exception as e:  # The runtime refused it
        await _areport(events, jid, None, e)
        return
    if task is None:
        await _areport(events, jid, None, StoppedError("the task was cancelled"))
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
    stop = this_task().stop
    while True:
        try:
            kind, what = control.recv(stop=stop)
        except ClosedError:
            return
        if kind == JOB:
            sync.start(what)
        elif kind == CLOSE:
            sync.close(None)
        elif kind == FORGET:
            running.forget(what)
        elif kind == CANCEL:
            jid, ctx = what
            if not sync.drop(jid):  # A sync job not begun ends there
                running.cancel(jid, ctx)
        elif kind == KILL:
            if not sync.drop(what):
                running.kill(what)
        else:
            raise ValueError(f"unknown control message {kind!r}")


def _report(
    events: Chan[Any], jid: int, result: Any, error: BaseException | None
) -> None:
    """Send job *jid*'s outcome to the scheduling process."""
    try:
        events.send((DONE, jid, result, _noted(error)))
    except Exception as e:  # The result or the error does not pickle
        events.send((DONE, jid, None, not_sent(describe(e))))


async def _areport(
    events: Chan[Any], jid: int, result: Any, error: BaseException | None
) -> None:
    """_report() from the worker's loop."""
    try:
        await events.asend((DONE, jid, result, _noted(error)))
    except Exception as e:
        await events.asend((DONE, jid, None, not_sent(describe(e))))


def _noted(error: BaseException | None) -> BaseException | None:
    """*error* with the worker's traceback added as a note."""
    if error is None or error.__traceback__ is None:
        return error
    note, refused = add_trace(error, "the worker", trace_of(error))
    if refused is not None:  # the task, looked up only then
        me = this_task()
        log_unnoted(me.lg, refused, me.id, "the worker", note)
    return error
