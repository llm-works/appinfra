# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: runs tasks in worker processes, coordinated by one task of its own.

What that task does is in dispatcher.py. Here is the side its callers see: the
Task it is, and spawn()."""

from __future__ import annotations

import contextlib
import functools
import itertools
from collections.abc import Callable
from typing import Any

from ...log import LoggerFactory
from ..chan import Chan, ClosedError
from ..chan.chan import Pickled, pickled
from ..chan.codec import MAX_CALL
from ..chan.link import describe
from ..core.args import _lg_suffix, _task_name, _task_target
from ..core.callables import _async_callable, _check_has_result
from ..core.runtime import Runtime
from ..core.sent import InScope
from ..core.task import Spawner, Target, Task, TaskDone, TaskKind
from ..errors import NotRunningError
from ..scope import Scope
from .dispatcher import Dispatcher
from .job import STOPPED, _Job, _JobTask
from .policy import DEFAULT_POLICY, Load, Policy
from .stub import Stub
from .worker import LOST, work


class Scheduler(Task):
    """Runs tasks in worker processes, placed and scaled by a Policy.

    spawn() returns a Task at once; the function and its arguments are pickled
    to a worker. A task its workers have no slot for waits its turn, and any
    number may: its wait_accepted() returns once a worker has it. In a worker,
    a spawn() with a target other than LOCAL is this scheduler's too (on a
    runtime with a spawner: only if it is that spawner, and not with ISOLATED),
    and a task that waits for what it spawned so gives its slot back meanwhile.
    A Scheduler is a Task: cancel() stops it, as its runtime's shutdown does,
    or the Scope it was given as ``scope=``, and wait() returns once every
    worker has ended, or raises what the scheduler failed with; kill() kills
    its workers. A task no worker has yet fails then, and a running one ends
    once its function has. On a thread, its kill is a thread's: it is lost at
    once, and its thread kills the workers and ends its tasks. In a process of
    its own, its kill kills that process; its workers are then killed, and its
    tasks ended, after its wait() has returned.

    Example:
        sched = Scheduler(rt, Policy(max_workers=8))
        tasks = [sched.spawn(render, path) for path in paths]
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
        # each worker's own TaskDone from the workers. Unbounded, and must stay
        # so: posted to (Chan.post()) from rt-io and loops, which must not wait;
        # nothing slows a sender down, so a backlog grows in memory
        self._events: Chan[Any] = Chan(None)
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
        self._become(serving)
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
        return dispatcher, on.spawn(call, name=name, target=Target.LOCAL), ended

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
        as for Runtime.spawn(). *target* is SCHED if None: the policy picks
        the worker. An ISOLATED task gets one of its own, outside
        max_workers, which kill() kills. *derive_lg* is the suffix of the
        task's logger below its worker's.

        Raises:
            TypeError: If *fn* and *args* do not pickle, *fn* by name, or
                exceed a frame; or if *fn* is an async generator function.
            ValueError: If *target* is LOCAL.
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
        *,
        nested: bool = False,
    ) -> Task:
        """spawn(); *nested*, for one of its own jobs."""
        self._check_running()
        _check_has_result(fn)
        scope = _scoped(spawner)  # may refuse: before the call is packed
        call = _packed(fn, args)
        lane, suffix = self._policy.lane(fn), _lg_suffix(derive_lg)
        isolated = _job_target(target) is Target.ISOLATED
        rt, jid = self._runtime, next(self._job_ids)
        job = _Job(
            jid,
            call,
            coroutine=_async_callable(fn),
            lane=lane,
            isolated=isolated,
            lg_suffix=suffix,
            name=_task_name(name),
            nested=nested,
            scope=scope,
        )
        # No call of its own here: a handle, which submits the job as an event.
        # Bound to the Scope it is in, for Runtime._scope_of() to find
        make = functools.partial(_JobTask, rt.lg, self._events, job)
        task = rt._admit(make, task_id, done, spawner if scope is not None else rt)
        task._on_end(functools.partial(self._task_ended, task, job.id))
        return task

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

    def _check_running(self) -> None:
        """NotRunningError once the scheduler shut down, or was told to stop,
        from what it failed with if it has."""
        if self._stopped():
            error = self._t.exception
            # In the message too: an error's cause does not cross to a child
            why = STOPPED if error is None else f"{STOPPED}: {describe(error)}"
            raise NotRunningError(why) from error

    def _stopped(self) -> bool:
        """True once the scheduler shut down, or was told to stop."""
        return self._dispatcher.down or self._t.stop.is_set()


def _job_target(target: object) -> Target:
    """Scheduler.spawn()'s *target*, SCHED for None; ValueError if LOCAL."""
    checked = _task_target(target, Target.SCHED)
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


def _scoped(spawner: Spawner) -> InScope | None:
    """The Scope a job spawned through *spawner* is in, as its worker needs
    it; TypeError if its task_type cannot be sent there."""
    return spawner._in_scope() if isinstance(spawner, Scope) else None


def _packed(fn: Callable[..., Any], args: tuple[Any, ...]) -> Pickled:
    """*fn* and *args*, pickled once for the worker; TypeError if they do not
    pickle, or exceed a frame."""
    try:
        call = pickled((fn, args))
    except Exception as e:  # A TimeoutError too: not a full lane
        raise _not_pickled(fn, e) from e
    if len(call.data) > MAX_CALL:
        raise _not_pickled(fn, ValueError(f"{len(call.data)} bytes exceed a frame"))
    return call


def _not_pickled(fn: Callable[..., Any], error: Exception) -> TypeError:
    """What spawn() raises for a call of *fn* that pickling failed for with *error*."""
    return TypeError(
        "a job's function and arguments are pickled to its worker: "
        f"{fn!r} or its arguments cannot be: {error}"
    )
