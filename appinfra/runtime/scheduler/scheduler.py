# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: runs tasks in worker processes, coordinated by one task of its own.

What that task does is in dispatcher.py. Here is the side its callers see: the
Task it is, spawn(), and the slots it counts."""

from __future__ import annotations

import contextlib
import functools
import itertools
import pickle
import threading
from collections.abc import Callable
from typing import Any

from ...log import LoggerFactory
from ..chan import Chan, ClosedError
from ..core.args import _lg_suffix, _task_name, _task_target
from ..core.runtime import Runtime
from ..core.task import Spawner, Target, Task, TaskDone, TaskKind
from ..errors import NoSlotError, NotRunningError
from ..scope import Scope
from .dispatcher import Dispatcher
from .job import STOPPED, _Job, _JobTask
from .policy import DEFAULT_POLICY, Lane, Load, Policy
from .stub import Stub
from .worker import LOST, work


class Scheduler(Task):
    """Runs tasks in worker processes, placed and scaled by a Policy.

    spawn() returns a Task at once; the function and its arguments are
    pickled to a worker. It takes as many tasks as its workers have slots
    for, and refuses one more with NoSlotError: a Pool in front waits for a
    slot. In a worker, a spawn() with a target other than LOCAL is this
    scheduler's too. A Scheduler is a Task: cancel() stops it, as its
    runtime's shutdown does, or the Scope it was given as ``scope=``,
    and wait() returns once every worker has ended, or raises what the
    scheduler failed with; kill() kills its workers. A task no worker has
    yet fails then, and a running one ends once its function has. On a
    thread, its kill is a thread's: it is lost at once, and its thread
    kills the workers and ends its tasks. In a process of its own, its
    kill kills that process; its workers are then killed, and its tasks
    ended, after its wait() has returned.

    Example:
        policy = Policy(max_workers=8)
        pool = Pool(Scheduler(rt, policy), policy.max_workers * policy.sync_slots)
        tasks = [pool.spawn(render, path) for path in paths]
        frames = [t.wait() for t in tasks]
    """

    # The call each worker process runs
    _worker = staticmethod(work)

    # What its task runs: the owner of its jobs and workers
    _dispatches: type[Dispatcher] = Dispatcher
    # That, or its stand-in here if the task runs in a process of its own
    _dispatcher: Dispatcher | Stub

    def __init__(
        self,
        rt: Runtime,
        policy: Policy = DEFAULT_POLICY,
        *,
        name: str = "sched",
        scope: Scope | None = None,
        kind: TaskKind = TaskKind.LOOP,
    ) -> None:
        """Start serving on *rt* per *policy*; its min_workers start now.

        The scheduler is a task of *scope*, which stops and waits for it as
        for any of its tasks. With None it is a task of *rt*, in no Scope,
        whichever task makes it. *kind* is what that task runs as: on the
        runtime's loop, or with TaskKind.THREAD on a thread of its own,
        which a held loop does not hold, and which its kill loses at once.
        With TaskKind.PROCESS it runs in a process of its own: *policy* is
        pickled to it, one that does not pickle failing the scheduler, and
        each task and outcome crosses to it and back.

        Raises:
            ValueError: If *scope* spawns on anything but *rt*: another
                runtime, or a Scheduler; or for a *kind* that is not a
                TaskKind.
        """
        on = _its_spawner(rt, scope)
        self._runtime = rt
        self._policy = policy
        self._job_ids = itertools.count(1)
        # To its task: SUBMIT and STOP from a job's Task; READY, DONE and
        # each worker's own TaskDone from the workers
        self._events: Chan[Any] = Chan(None)
        # Jobs taken and not ended, per lane, against the slots its workers
        # can have at most: spawn() refuses one more (_take())
        self._taken = dict.fromkeys(Lane, 0)
        self._taking = threading.Lock()
        self._serve(on, kind, name)

    def _serve(self, on: Runtime | Scope, kind: TaskKind, name: str) -> None:
        """Start what serves its events as a task of *kind* on *on*, and be
        that task."""
        ended: Callable[[TaskDone], None]
        if kind is TaskKind.PROCESS:
            stub = self._in_process(on, name)
            self._dispatcher, serving, ended = stub, stub.task, stub.ended
        else:
            self._dispatcher, serving, ended = self._here(on, kind, name)
        # The scheduler is that task: its cancel(), wait() and the rest are
        # this object's
        self._rt, self._t = serving._rt, serving._t
        # Even if it ends before its first step, or never runs: a job it never
        # took is not left waiting
        self._on_end(ended)
        self._when_returned(self._dispatcher.returned)

    def _in_process(self, on: Runtime | Scope, name: str) -> Stub:
        """The stand-in of a dispatcher run in a process task spawned on *on*."""
        return Stub(
            self._runtime,
            self,
            on,
            dispatches=self._dispatches,
            policy=self._policy,
            name=name,
            events=self._events,
            worker=self._worker,
        )

    def _here(
        self, on: Runtime | Scope, kind: TaskKind, name: str
    ) -> tuple[Dispatcher, Task, Callable[[TaskDone], None]]:
        """A dispatcher, its call spawned on *on* as a task of *kind*, and
        that task's end hook."""
        dispatcher = self._dispatches(
            LoggerFactory.derive(self._runtime.lg, name),
            self._runtime,
            policy=self._policy,
            name=name,
            events=self._events,
            spawner=self,  # a job spawned in a worker is this scheduler's
            worker=self._worker,
        )
        call, ended = _its_call(dispatcher, kind)
        return dispatcher, on.spawn(call, name=name), ended

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> Task:
        """Call *fn*(*args*) as a task in a worker, and return its Task.

        Its cancel() stops the call and its kill() hard-stops it; it ends
        with the call's outcome. A task lost by its kill keeps its slot, and
        its worker takes no more tasks: see Task.lost. *name* and *done* are
        as for Runtime.spawn(). *target* is GLOBAL if None: the policy picks
        the worker. An ISOLATED task gets one of its own, outside
        max_workers, which kill() kills. *derive_lg* is the suffix of the
        task's logger below its worker's.

        Raises:
            TypeError: If *fn* cannot be pickled by name.
            ValueError: If *target* is LOCAL.
            NoSlotError: If every slot of the task's lane is taken.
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
        """spawn(); a spawn from a worker gives its Task's id as *task_id*."""
        # *spawner* is not used: the Task here spawns nothing, its call does in a worker
        if self._stopped():
            raise NotRunningError(STOPPED)
        _check_picklable(fn)
        lane, suffix = self._policy.lane(fn), _lg_suffix(derive_lg)
        isolated = _job_target(target) is Target.ISOLATED
        rt, jid = self._runtime, next(self._job_ids)
        job = _Job(jid, fn, args, lane, isolated, suffix, _task_name(name))
        # No call of its own here: a handle, which submits the job as an event
        make = functools.partial(_JobTask, rt.lg, self._events, job)
        self._take(job, 1)
        try:
            task = rt._admit(make, task_id, done, rt)
        except BaseException:
            self._take(job, -1)
            raise
        # Its slot goes back as a Pool's does, and before one's: once its
        # call has ended, which for a lost job is when its function returns
        task._when_returned(functools.partial(self._take, job, -1))
        task._on_end(functools.partial(self._task_ended, task, job.id))
        return task

    def _take(self, job: _Job, count: int) -> None:
        """Count *job* in its lane's slots, or out (-1): NoSlotError if none is free."""
        if job.isolated:  # on a worker of its own: it takes none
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
        """The tasks waiting and the live workers, as its task saw them last;
        in a process of its own, empty once that process has ended."""
        return self._dispatcher.snapshot

    def _stopped(self) -> bool:
        """True once the scheduler shut down, or was told to stop."""
        return self._dispatcher.down or self._t.stop.is_set()


def _job_target(target: object) -> Target:
    """Scheduler.spawn()'s *target*, GLOBAL for None; ValueError if LOCAL."""
    checked = _task_target(target, Target.GLOBAL)
    if checked is Target.LOCAL:
        raise ValueError("a job runs in a worker process: it cannot be LOCAL")
    return checked


def _its_spawner(rt: Runtime, scope: Scope | None) -> Runtime | Scope:
    """What spawns a scheduler's task: *scope*, which must spawn on *rt*, or *rt*."""
    if scope is None:
        return rt
    if scope._base() is not rt:
        raise ValueError(
            "a Scheduler's scope spawns on its runtime: "
            f"this one spawns on {scope._base()!r}"
        )
    return scope


def _its_call(
    dispatcher: Dispatcher, kind: TaskKind
) -> tuple[Callable[[], Any], Callable[[TaskDone], None]]:
    """What a scheduler's task calls to run as *kind*, on the loop or on a
    thread, and its end hook."""
    if kind is TaskKind.LOOP:
        return dispatcher.run, dispatcher.ended
    if kind is TaskKind.THREAD:
        return dispatcher.run_on_thread, dispatcher.ended_on_thread
    raise ValueError(
        f"a Scheduler runs on the loop, a thread or a process, not as {kind!r}"
    )


def _check_picklable(fn: Callable[..., Any]) -> None:
    """Raise TypeError if *fn* cannot be pickled to a worker."""
    try:
        pickle.dumps(fn)
    except Exception as e:
        raise TypeError(
            f"a job's function is pickled to its worker: {fn!r} cannot be: {e}"
        ) from e
