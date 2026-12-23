# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler whose task runs in a process of its own: that process's call,
and the caller's side of it.

The Dispatcher runs there. Jobs and their stops go to it as events and each
job's outcome comes back; one thread here passes both on, so spawn() waits
for nothing. Its workers are spawned by the main runtime."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import threading
import time
from collections.abc import Callable
from typing import Any

from ..chan import Chan, ClosedError, Latest
from ..chan.stop import StopSignal
from ..chan.waiter import on_io
from ..core.runtime import Runtime
from ..core.task import (
    Binding,
    H,
    Spawner,
    SpawnsFor,
    Target,
    Task,
    TaskDone,
    _spawn_in,
    this_task,
)
from ..errors import StoppedError, TaskLostError
from ..scope import Scope
from .dispatcher import Dispatcher
from .job import STOPPED, SUBMIT, Settles, _Job
from .policy import Lane, Load, Policy

# From the scheduler's process, on the caller's events Chan
OUTCOME = "outcome"  # (OUTCOME, job id, result, error): the job ended
ACCEPTED = "accepted"  # (ACCEPTED, job id): a worker has the job
DOWN = "down"  # (DOWN,): it shut down, ahead of the jobs it fails for that

# Seconds the scheduler's process waits to hand its events Chan to its
# caller's: the failure path, as that process only has to take it
_UP_DUE = 60.0


class _Reports:
    """A job's handle in the scheduler's process: its outcome goes *back*."""

    def __init__(self, back: Chan[Any], jid: int) -> None:
        self._back = back
        self._jid = jid
        self.stop = StopSignal()  # never set there: a stop comes as an event

    def __reduce__(self) -> tuple[type[_Reports], tuple[Chan[Any], int]]:
        return _Reports, (self._back, self._jid)

    def settle(self, result: Any, error: BaseException | None) -> None:
        """Send the outcome; one that does not cross goes as an error."""
        try:
            self._back.post((OUTCOME, self._jid, result, error))
        # Whatever it raised, a ClosedError as it pickled too; on a link that
        # has ended, its caller has ended it already, and the fallback fails too
        except Exception as e:
            why = RuntimeError(f"the task's outcome does not cross to its caller: {e}")
            with contextlib.suppress(Exception):
                self._back.post((OUTCOME, self._jid, None, why))

    def begin(self) -> bool:
        """Settles.begin(): always; a stop comes here as an event."""
        return True

    def accept(self) -> None:
        """Tell the caller's process that a worker has the job."""
        with contextlib.suppress(ClosedError):  # its caller has ended it already
            self._back.post((ACCEPTED, self._jid))


def serve(
    dispatches: type[Dispatcher],
    policy: Policy,
    name: str,
    worker: Callable[..., None],
    up: Chan[Chan[Any]],
    loads: Chan[Load],
    back: Chan[Any],
) -> None:
    """The call of a scheduler's process task: a Dispatcher, served on this
    thread. Its events Chan goes *up* to its caller, its load to *loads*,
    and its shutdown *back* on its caller's events."""
    task = this_task()
    # The child's runtime stand-in, not its runtime: a worker spawned through
    # it is owned, so it is cancelled as this process's runtime stops. The
    # main runtime spawns it, bound to the Scheduler (Workers)
    rt = task._binding
    assert isinstance(rt, SpawnsFor)
    # Unbounded, as Scheduler._events: posted to, so it must stay so
    events: Chan[Any] = Chan(None)
    dispatcher = dispatches(
        task.lg,
        rt,
        policy=policy,
        name=name,
        events=events,
        spawner=rt,
        worker=worker,
        on_load=functools.partial(_report, loads),
        on_down=functools.partial(_report, back, (DOWN,)),
    )
    up.send(events, timeout=_UP_DUE)
    dispatcher.run_on_thread()


def _report(chan: Chan[Any], value: Any) -> None:
    with contextlib.suppress(Exception):  # its caller is gone, or going
        chan.post(value)


class Workers:
    """What the scheduler's process task spawns through in the main process:
    its workers. Each is bound to the scheduler, so that what a job spawns
    there with a target other than LOCAL is a job of the scheduler."""

    def __init__(self, rt: Runtime, sched: Spawner) -> None:
        self._rt = rt
        self._sched = sched
        self._lock = threading.Lock()
        self._tasks: list[Task] = []  # the workers not seen ended

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[H] | None = None,
    ) -> H:
        """As _spawn_for(). Called by nothing: with it Workers is a SpawnsFor,
        which Runtime._places() checks before it spawns through one."""
        return _spawn_in(scope, self, (fn, args, name, done, target, derive_lg))

    @on_io
    def _spawn_for(
        self,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """rt-io: spawn what the scheduler's process asked for, its worker."""
        # *binding* is not used: a worker spawns through the scheduler
        call = (fn, args, name, done, target, derive_lg, task_id)
        task = self._rt._spawn_for(self._sched, *call)
        with self._lock:
            self._tasks = [t for t in self._tasks if t.alive()] + [task]
        return task

    def kill(self) -> None:
        """Hard-stop every worker still running."""
        with self._lock:
            tasks, self._tasks = self._tasks, []
        for task in tasks:
            if task.alive():
                task.kill()


class Stub:
    """The caller's side: the scheduler's process task, and the thread that
    passes jobs to it and their outcomes back. Stands where a Dispatcher
    does for a Scheduler of another kind: ``snapshot``, ``down``, ended()
    and returned()."""

    def __init__(
        self,
        rt: Runtime,
        sched: Spawner,
        scope: Scope | None,
        *,
        dispatches: type[Dispatcher],
        policy: Policy,
        name: str,
        events: Chan[Any],
        worker: Callable[..., None],
    ) -> None:
        """Start a *dispatches* per *policy* as a process task of *rt*'s in
        *scope*. *events* is what the jobs' Tasks of *sched* send on."""
        self._events = events
        # The scheduler's own events Chan, homed in its process, sent once
        self._up: Chan[Chan[Any]] = Chan(1)
        loads: Chan[Load] = Chan(None)  # unbounded: posted to (_report())
        self._load: Latest[Load] = Latest(_no_load())
        self._unfollow = self._load.follow(loads)
        self._workers = Workers(rt, sched)
        self._error: BaseException | None = None  # what the jobs left end with
        # True once its process has said it shut down, or has ended
        self.down = False
        args = (dispatches, policy, name, worker, self._up, loads, events)

        def spawn(name: str | None) -> Task:
            # Held by the scope; what it spawns goes through the workers
            call = (self._workers, serve, args, name, None, Target.ISOLATED, name)
            return rt._spawn_as(*call, held_by=scope)

        self.task = spawn(name) if scope is None else scope._hold(spawn, name)
        try:
            # Bound to the scheduler, as its workers: stopped when they are
            call = (self._pump, (), f"{name}-stub", None, Target.LOCAL, None)
            rt._spawn_for(sched, *call).detach()
        except BaseException:
            self.task.kill()
            raise

    @property
    def snapshot(self) -> Load:
        """The load the scheduler's process reported last."""
        return self._load.get()

    def ended(self, done: TaskDone) -> None:
        """The process task has ended, on any thread: a worker it left is
        killed, and the thread here ends the jobs left."""
        # Its own stop or loss ends them as stopped; a failure, with it
        stopped = isinstance(done.error, (StoppedError, TaskLostError))
        self._error = None if stopped else done.error
        self.down = True
        self._workers.kill()
        self._unfollow()
        self._load.set(_no_load())
        self._events.close()
        self._up.close()

    def returned(self) -> None:
        """Nothing: ended() covers a process that never ran."""

    def _pump(self) -> None:
        """The thread's call. In an empty context: this task's stop, the
        runtime's shutdown, must not end its waits before the scheduler's
        process has ended."""
        contextvars.Context().run(self._pumping, this_task().stop)

    def _pumping(self, stop: StopSignal) -> None:
        handles: dict[int, Settles] = {}
        try:
            try:
                remote = self._up.recv(stop=stop)
            except StoppedError:  # its process, still starting, hears no stop
                self.task.kill()
                remote = self._up.recv()
            while True:
                self._pass(remote, handles, self._events.recv())
        except ClosedError:  # ended(): the scheduler's process task has
            pass
        finally:
            self._ended(handles)

    def _pass(self, remote: Chan[Any], handles: dict[int, Settles], event: Any) -> None:
        """Settle a job with its outcome, or pass *event* on to the process."""
        if event[0] == OUTCOME:
            _settle(handles, event)
        elif event[0] == ACCEPTED:
            _accept(handles, event[1])
        elif event[0] == SUBMIT:
            self._submit(remote, handles, event[1])
        elif event[0] == DOWN:  # spawn() refuses from here on
            self.down = True
        else:  # its process gone, the event is dropped: ended() ends the pump
            with contextlib.suppress(ClosedError):
                remote.post(event)

    def _submit(
        self, remote: Chan[Any], handles: dict[int, Settles], job: _Job
    ) -> None:
        """Send a copy of *job* whose outcome comes back here. A send, not a
        post: what pickling or unpickling it raised fails the job."""
        assert job.handle is not None  # set as its Task was made
        if not job.handle.begin():  # stopped before this was read: never sent
            job.handle.settle(None, StoppedError("the task was stopped"))
            return
        handles[job.id] = job.handle
        copy = job.handed_to(_Reports(self._events, job.id))
        try:
            remote.send((SUBMIT, copy))
        except ClosedError:  # its process is ending: _ended() ends the job
            pass
        except Exception as e:
            handles.pop(job.id).settle(None, e)

    def _ended(self, handles: dict[int, Settles]) -> None:
        """Settle the outcomes and tell the acceptances that came, then end
        every job left."""
        self._events.close()
        self._up.close()
        with contextlib.suppress(ClosedError, TimeoutError):
            while True:
                event = self._events.recv(timeout=0)
                if event[0] == OUTCOME:
                    _settle(handles, event)
                elif event[0] == ACCEPTED:
                    _accept(handles, event[1])
                elif event[0] == SUBMIT:
                    handles[event[1].id] = event[1].handle
        error = self._error or StoppedError(STOPPED)
        for handle in handles.values():
            handle.settle(None, error)


def _settle(handles: dict[int, Settles], event: tuple[Any, ...]) -> None:
    """Settle the job of an OUTCOME *event*, unless it was ended already."""
    _, jid, result, error = event
    handle = handles.pop(jid, None)
    if handle is not None:
        handle.settle(result, error)


def _accept(handles: dict[int, Settles], jid: int) -> None:
    """Tell the job *jid* that a worker has it, unless it was ended already."""
    handle = handles.get(jid)
    if handle is not None:
        handle.accept()


def _no_load() -> Load:
    return Load(time.monotonic(), dict.fromkeys(Lane, 0), (), 0)
