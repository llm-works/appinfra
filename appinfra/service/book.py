# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps of its runs: names, dependencies, holds,
restarts and lookups."""

from __future__ import annotations

import dataclasses
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..log import Logger
from ..runtime import (
    ChanReply,
    Promise,
    Scope,
    StoppedError,
    Task,
    TaskDone,
    TaskLostError,
)
from .errors import DependencyCycleError, DependencyError, DuplicateServiceError
from .messages import (
    READY,
    Current,
    Finalizing,
    Forget,
    Launch,
    Readiness,
    Ready,
    Remove,
    Spawned,
    Stopped,
)
from .restart import RestartPolicy, Restarts, counter

# Spawns a service's next run, as Services.spawn() does: its Spawned
Respawn = Callable[[Launch], Spawned]

# What a restart spawns again, and how the run before it ended
_Next = tuple[Launch, BaseException | None]


@dataclass(slots=True)
class _Run:
    """A service's task the manager took; *go* while it is held pending."""

    name: str
    depends_on: tuple[str, ...]
    ready: Readiness
    go: Promise[None] | None
    launch: Launch  # what a restart spawns again
    refused: bool = False  # stopped before it started: never restarted
    removed: bool = False  # its service removed: never restarted
    stopped: bool = False  # it ended with its stop set: never restarted
    # Stopped as the Services stops: answered once no run depends on it
    ending: ChanReply[None] | None = None
    # The restarts counted before it, passed on from run to run of one spawn
    counted: deque[float] | None = None

    def let_finalize(self) -> None:
        """Answer its ask to finalize, if it waits."""
        if self.ending is not None:
            self.ending.answer(None)
            self.ending = None


class _Dependents:
    """Per service name, the runs depending on it: those still held on it,
    and how many, held or let go, have not ended."""

    def __init__(self) -> None:
        self._held: dict[str, set[int]] = {}  # task ids not let go yet
        self._count: dict[str, int] = {}  # runs not ended, held or not

    def add(self, task_id: int, depends_on: tuple[str, ...]) -> None:
        """Run *task_id*, held, depends on each of *depends_on*."""
        for name in depends_on:
            self._held.setdefault(name, set()).add(task_id)
            self._count[name] = self._count.get(name, 0) + 1

    def let_go(self, task_id: int, depends_on: tuple[str, ...]) -> None:
        """Run *task_id* is held no more; it still depends on them."""
        for name in depends_on:
            held = self._held.get(name)
            if held is not None:
                held.discard(task_id)
                if not held:
                    del self._held[name]

    def end(self, task_id: int, depends_on: tuple[str, ...]) -> list[str]:
        """Run *task_id* has ended; the names no run depends on any more."""
        self.let_go(task_id, depends_on)
        unused = []
        for name in depends_on:
            left = self._count[name] - 1
            if left:
                self._count[name] = left
            else:
                del self._count[name]
                unused.append(name)
        return unused

    def held_on(self, name: str) -> list[int]:
        """The runs held on *name*, by task id."""
        return sorted(self._held.get(name, ()))

    def used(self, name: str) -> bool:
        """True while a run depending on *name* has not ended."""
        return name in self._count


# A lookup waiting for a run: the task id of the run it looks past, its reply
_Lookup = tuple[int | None, ChanReply[Task | None]]


class _Lookups:
    """Per service name, the lookups waiting for a run of it."""

    def __init__(self) -> None:
        self._waiting: dict[str, list[_Lookup]] = {}

    def add(self, name: str, after: int | None, reply: ChanReply[Task | None]) -> None:
        """Wait for a run of *name* other than *after*, answered on *reply*."""
        self._waiting.setdefault(name, []).append((after, reply))

    def forget(self, name: str, reply: ChanReply[Task | None]) -> None:
        """Drop the lookup answered on *reply*."""
        left = [entry for entry in self._waiting.get(name, []) if entry[1] is not reply]
        if left:
            self._waiting[name] = left
        else:
            self._waiting.pop(name, None)

    def names(self) -> list[str]:
        """The names with a lookup waiting."""
        return list(self._waiting)

    def answer(
        self, name: str, holder: int | None, task: Task | None, final: bool
    ) -> None:
        """Answer those of *name* that *task*, the run of *holder*, can: each
        not looking past it; with None if *final*, none holding it nor to."""
        left = []
        for after, reply in self._waiting.pop(name, []):
            if task is not None and holder != after:
                reply.answer(task)
            elif final:
                reply.answer(None)
            else:
                left.append((after, reply))  # its end, or its restart, to come
        if left:
            self._waiting[name] = left

    def close(self) -> None:
        """Answer each still waiting with None."""
        for waiting in self._waiting.values():
            for _, reply in waiting:
                reply.answer(None)
        self._waiting.clear()


def _is_settled_ready(ready: Readiness) -> bool:
    """True if *ready* is settled ready, not failed by a settle lost on its way."""
    if not ready.is_settled():
        return False
    try:
        ready.wait(0)
    except Exception:
        return False
    return True


class Book:
    """The state of a Services' runs, read and written by its manager alone;
    it spawns their restarts."""

    def __init__(self, lg: Logger, scope: Scope[Any], respawn: Respawn) -> None:
        self._lg = lg
        self._scope = scope
        self._respawn = respawn
        self._restarts: Restarts[_Next] = Restarts()
        self._stopping = False  # no restart from now on
        self._lookups = _Lookups()
        self._runs: dict[int, _Run] = {}  # each run taken, by task id
        self._names: dict[str, int] = {}  # the task id holding each name
        self._dependents = _Dependents()

    def spawned(self, msg: Spawned) -> bool:
        """Take *msg*'s task under its name, held for its dependencies; or
        refuse it. True if taken."""
        if self._stopping or self._scope.task(msg.task_id) is None:
            return False  # cancelled with the Services, or ended while pending
        # A name is held through a restart due, as by its run
        if self._holder(msg.name) is not None or self._restarts.pending(msg.name):
            self._refuse(msg, DuplicateServiceError(msg.name), "duplicate service name")
            return False
        cycle = self._cycle(msg.name, msg.depends_on)
        if cycle is not None:
            # Never taken: those waiting on its name wait on, as for one not spawned
            self._refuse(msg, DependencyCycleError(cycle), "service dependency cycle")
            return False
        self._names[msg.name] = msg.task_id
        run = _Run(msg.name, msg.depends_on, msg.ready, msg.go, msg.launch)
        self._runs[msg.task_id] = run
        self._dependents.add(msg.task_id, msg.depends_on)
        self._release(msg.task_id)
        self._answer(msg.name)
        return True

    def ready(self, msg: Ready) -> None:
        """The run of *msg* is ready: let go those held for it."""
        run = self._runs.get(msg.task_id)
        if run is None:
            return  # ended, and its end taken
        # Settled by the run too, on its way here: the first one counts
        run.ready.settle(None)
        if not _is_settled_ready(run.ready):
            return  # never ready here
        run.ready = READY  # its own is the handle's to keep, not the book's
        policy = run.launch.restart
        if policy is not None and policy.window is None:
            run.counted = None  # restarts in a row count from 0 again
        if not self._is_ready(run.name):
            return
        for task_id in self._dependents.held_on(run.name):
            self._release(task_id)

    def stopped(self, msg: Stopped | Finalizing) -> None:
        """The run of *msg* ended with its stop set, though it may have returned."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            run.stopped = True

    def finalizing(self, msg: Finalizing) -> None:
        """The run of *msg*, stopped, is to finalize: answered at once, or as
        the Services stops, once no run depends on it."""
        self.stopped(msg)
        run = self._runs.get(msg.task_id)
        if run is not None and self._holds(run):
            run.ending = msg.reply
        else:
            msg.reply.answer(None)

    def ended(self, done: TaskDone) -> None:
        """The task of *done* has ended: free its name, restart it or fail those held for it."""
        if done.overdue is not None:
            return  # a lost task's second end: the first one counted
        run = self._runs.pop(done.task_id, None)
        if run is None:
            return
        run.let_finalize()  # lost waiting: it finalizes, if it can
        for name in self._dependents.end(done.task_id, run.depends_on):
            self._let_finalize(name)
        if self._names.get(run.name) == done.task_id:
            del self._names[run.name]
            policy = self._restart_policy(run, done.error)
            if policy is not None:
                counted = counter(policy) if run.counted is None else run.counted
                self._restarts.want(run.name, policy, counted, (run.launch, done.error))
                self._answer(run.name)
            else:
                self._give_up(run.name, done.error)

    def expire(self, now: float) -> float | None:
        """Spawn the restarts due by *now*; the next one due, if any."""
        return self._restart(now)

    def remove(self, msg: Remove) -> None:
        """End service *msg.name* for good: cancel its run as
        Task.cancel(*msg.timeout*) does, or drop its restart."""
        holder = self._names.get(msg.name)
        if holder is not None:  # its task may have ended, its end yet to come
            run = self._runs[holder]
            run.removed = True
            run.let_finalize()  # held already: cut loose now
            task = self._scope.task(holder)
            if task is not None:
                task.cancel(msg.timeout)
            msg.reply.answer(task)
            return
        dropped = self._restarts.drop(msg.name)
        if dropped is not None:
            self._give_up(msg.name, dropped[1])
        msg.reply.answer(None)

    def current(self, msg: Current) -> None:
        """Answer *msg*, at once or once its next run is spawned or none will be."""
        self._lookups.add(msg.name, msg.after, msg.reply)
        self._answer(msg.name)

    def forget(self, msg: Forget) -> None:
        """Drop the lookup of *msg*, its caller gone."""
        self._lookups.forget(msg.name, msg.reply)

    def stop_restarts(self) -> None:
        """Restart nothing from now on; those waiting on a restart fail. Once only."""
        if self._stopping:
            return
        self._stopping = True
        for name, (_, error) in self._restarts.cancel():
            self._give_up(name, error)
        for name in self._lookups.names():
            self._answer(name)

    def closed(self) -> None:
        """The manager has stopped: no run follows any lookup still waiting,
        and a run waiting to finalize goes on."""
        self._lookups.close()
        for run in self._runs.values():
            run.let_finalize()

    def running(self) -> bool:
        """True while a run taken has not ended."""
        return bool(self._runs)

    def _holds(self, run: _Run) -> bool:
        """True if *run*, stopped, waits to finalize for the runs on it."""
        # _stopping is set before a run stopped with the Services asks: the
        # runtime marks every stop of a cancel before it cancels any task, so
        # the manager sees its own stop set as it takes the first such ask.
        # One removed was cut loose from those depending on it: it waits for none
        return self._stopping and not run.removed and self._dependents.used(run.name)

    def _let_finalize(self, name: str) -> None:
        """No run depends on *name* any more: the run holding it, waiting to
        finalize, goes on."""
        holder = self._names.get(name)
        run = None if holder is None else self._runs.get(holder)
        if run is not None:
            run.let_finalize()

    def _restart_policy(
        self, run: _Run, error: BaseException | None
    ) -> RestartPolicy | None:
        """*run*'s restart policy if it restarts after an end with *error*, else None."""
        policy = run.launch.restart
        if policy is None or self._stopping or run.refused or run.removed:
            return None
        if isinstance(error, TaskLostError):
            return None
        if run.stopped or isinstance(error, StoppedError):
            return None
        return policy if error is not None or policy.on == "always" else None

    def _restart(self, now: float) -> float | None:
        """Schedule each restart wanted, spawn each due; the next due, if any."""
        self._schedule(now)
        for name, counted, (launch, error) in self._restarts.due(now):
            self._run_again(name, counted, launch, error)
        self._schedule(now)  # those a factory failed, counted as failed runs
        return self._restarts.next_due()

    def _schedule(self, now: float) -> None:
        """Schedule each restart wanted; give up on those past the limit."""
        for name, (_, error) in self._restarts.schedule(now):
            self._lg.warning(
                "service not restarted: restart limit", extra={"service": name}
            )
            self._give_up(name, error)

    def _run_again(
        self,
        name: str,
        counted: deque[float],
        launch: Launch,
        error: BaseException | None,
    ) -> None:
        """Spawn the next run of *name* from *launch*, its restart due."""
        try:
            launch = _remade(launch)
        except Exception as e:
            self._lg.warning(
                "service factory failed", extra={"service": name, "exception": e}
            )
            assert launch.restart is not None, "restarted by its policy"
            self._restarts.want(name, launch.restart, counted, (launch, e))
            return
        made = getattr(launch.service, "name", None)  # a factory's, unchecked
        if made != name:
            self._lg.warning(
                "service not restarted: factory made another",
                extra={"service": name, "made": made},
            )
            self._give_up(name, error)
            return
        self._spawn_again(name, counted, launch, error)

    def _spawn_again(
        self,
        name: str,
        counted: deque[float],
        launch: Launch,
        error: BaseException | None,
    ) -> None:
        """Spawn the next run of *name* from *launch*, *counted* passed on to
        it; give up if refused."""
        try:
            msg = self._respawn(launch)
        # The Services is closing, or a factory's object cannot run
        except Exception as e:
            self._lg.warning(
                "service not restarted", extra={"service": name, "exception": e}
            )
            self._give_up(name, e)
            return
        if self.spawned(msg):
            self._runs[msg.task_id].counted = counted
            self._lg.info("service restarted", extra={"service": name})
        else:
            self._give_up(name, error)

    def _give_up(self, name: str, error: BaseException | None) -> None:
        """No run of *name* follows: fail those waiting, by *error*, and answer."""
        self._fail_waiting(name, error)
        self._answer(name)

    def _answer(self, name: str) -> None:
        """Answer the lookups of *name* that its runs can answer now."""
        holder = self._names.get(name)
        task = None if holder is None else self._scope.task(holder)
        final = holder is None and not self._restarts.pending(name)
        self._lookups.answer(name, holder, task, final)

    def _refuse(self, msg: Spawned, error: Exception, message: str) -> None:
        """Stop *msg*'s task before it starts: its readiness tells *error*."""
        self._lg.warning(message, extra={"service": msg.name, "exception": error})
        msg.ready.fail(error)
        msg.go.fail(error)  # its gate stops the task

    def _release(self, task_id: int) -> None:
        """Let *task_id*'s task go if held and its dependencies are ready."""
        run = self._runs[task_id]
        go = run.go
        if go is None or not all(map(self._is_ready, run.depends_on)):
            return
        self._unhold(task_id, run)
        go.settle(None)

    def _fail_waiting(self, name: str, cause: BaseException | None) -> None:
        """Refuse each run held for *name*, which ended by *cause*."""
        for task_id in self._dependents.held_on(name):
            run = self._runs[task_id]
            go = run.go
            if go is None:  # let go meanwhile: never, while it waits
                continue
            error = DependencyError(run.name, name)
            error.__cause__ = cause
            self._lg.warning(
                "service dependency ended",
                extra={"service": run.name, "dependency": name, "exception": error},
            )
            self._unhold(task_id, run)
            run.refused = True
            run.ready.fail(error)
            go.fail(error)  # its gate stops the task

    def _unhold(self, task_id: int, run: _Run) -> None:
        """*task_id*'s run waits no more."""
        run.go = None
        self._dependents.let_go(task_id, run.depends_on)

    def _holder(self, name: str) -> int | None:
        """The task id of the run holding *name*, if its task is alive."""
        # One ended whose end is yet to come here frees the name: a caller
        # that saw it end may spawn its successor at once
        holder = self._names.get(name)
        if holder is None or self._scope.task(holder) is None:
            return None
        return holder

    def _is_ready(self, name: str) -> bool:
        """True if the run holding *name* was let go, is ready and is alive."""
        # Alive by the scope, which knows an end before its TaskDone is taken
        # here: a run let go must find those it depends on running
        holder = self._holder(name)
        if holder is None:
            return False
        run = self._runs[holder]
        return run.go is None and _is_settled_ready(run.ready)

    def _cycle(self, name: str, depends_on: tuple[str, ...]) -> list[str] | None:
        """The names on the dependency cycle *name* would close, if any."""
        stack = [(dep, [name, dep]) for dep in depends_on]
        seen: set[str] = set()
        while stack:
            dep, path = stack.pop()
            if dep == name:
                return path
            # As the stop orders them: a run ended, its end yet to come, too
            holder = self._names.get(dep)
            if dep in seen or holder is None:
                continue
            seen.add(dep)
            stack.extend((nxt, [*path, nxt]) for nxt in self._runs[holder].depends_on)
        return None


def _remade(launch: Launch) -> Launch:
    """*launch*, with a service its factory made if it has one."""
    if launch.make is None:
        return launch
    return dataclasses.replace(launch, service=launch.make())
