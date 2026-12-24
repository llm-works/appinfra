# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps of its runs: names, dependencies, holds,
restarts and lookups."""

from __future__ import annotations

import dataclasses
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

from ..log import Logger
from ..runtime import (
    ChanReply,
    Promise,
    Scope,
    StoppedError,
    Task,
    TaskDone,
    TaskLostError,
    TaskState,
)
from .errors import (
    DependencyCycleError,
    DependencyError,
    DuplicateServiceError,
    SetupError,
)
from .messages import (
    READY,
    Current,
    Forget,
    Launch,
    Readiness,
    Ready,
    Remove,
    Retired,
    Spawned,
)
from .restart import RestartPolicy, Restarts, counter

# Spawns a service's next run, as Services.spawn() does: its Spawned
Respawn = Callable[[Launch], Spawned]


class _Next(NamedTuple):
    """A restart to come: what it spawns again, and after which runs."""

    launch: Launch
    error: BaseException | None  # how the last run ended
    first: int  # the task id of the first, the one spawned


@dataclass(slots=True)
class _Run:
    """A service's task the manager took; *go* while it is held pending."""

    name: str
    depends_on: tuple[str, ...]
    ready: Readiness
    go: Promise[None] | None
    launch: Launch  # what a restart spawns again
    task: Task
    first: int  # the task id of the run spawned, its own if it is no restart
    refused: bool = False  # stopped before it started: never restarted
    removed: bool = False  # its service removed, or retired: never restarted
    # The restarts counted before it, passed on from run to run of one spawn
    counted: deque[float] | None = None


class _Held:
    """Per service name, the runs held on it: not let go to start yet."""

    def __init__(self) -> None:
        self._on: dict[str, set[int]] = {}  # their task ids

    def add(self, task_id: int, depends_on: tuple[str, ...]) -> None:
        """Run *task_id* is held on each of *depends_on*."""
        for name in depends_on:
            self._on.setdefault(name, set()).add(task_id)

    def let_go(self, task_id: int, depends_on: tuple[str, ...]) -> None:
        """Run *task_id* is held on them no more."""
        for name in depends_on:
            held = self._on.get(name)
            if held is not None:
                held.discard(task_id)
                if not held:
                    del self._on[name]

    def on(self, name: str) -> list[int]:
        """The runs held on *name*, by task id."""
        return sorted(self._on.get(name, ()))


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


class Node(NamedTuple):
    """A service in the dependency graph: its run's task id, and the names it
    depends on."""

    task_id: int
    depends_on: tuple[str, ...]


class Book:
    """The state of a Services' runs, its manager's alone but for
    stop_starts(); it spawns their restarts."""

    def __init__(self, lg: Logger, scope: Scope[Any], respawn: Respawn) -> None:
        self._lg = lg
        self._scope = scope
        self._respawn = respawn
        self._restarts: Restarts[_Next] = Restarts()
        self._lookups = _Lookups()
        # Held to change the three below, and by stop_starts() to read them
        self._lock = threading.Lock()
        self._stopping = False  # no run is taken, let go or restarted any more
        self._runs: dict[int, _Run] = {}  # each run taken, by task id
        self._names: dict[str, int] = {}  # the task id holding each name
        self._held = _Held()

    def stop_starts(self) -> dict[str, Node]:
        """Start no run from now on; the services there are, by name. From any
        thread, as a cancel comes."""
        with self._lock:
            self._stopping = True
            return {
                name: Node(task_id, self._runs[task_id].depends_on)
                for name, task_id in self._names.items()
            }

    def spawned(self, msg: Spawned) -> bool:
        """Take *msg*'s task under its name, held for its dependencies; or
        refuse it. True if taken."""
        task = self._scope.task(msg.task_id)
        if self._stopping or task is None:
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
        run = _Run(
            msg.name, msg.depends_on, msg.ready, msg.go, msg.launch, task, task.id
        )
        with self._lock:
            if self._stopping:  # meanwhile: the cancel, not knowing it, tells it
                return False
            self._names[msg.name] = msg.task_id
            self._runs[msg.task_id] = run
        self._held.add(msg.task_id, msg.depends_on)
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
        for task_id in self._held.on(run.name):
            self._release(task_id)

    def ended(self, done: TaskDone) -> None:
        """The task of *done* has ended: free its name, restart it or fail those held for it."""
        self._log_end(done)
        if done.overdue is not None:
            return  # a lost task's second end: the first one counted
        run, named = self._drop(done.task_id)
        if run is None:
            return
        self._held.let_go(done.task_id, run.depends_on)
        if not named:
            return
        policy = self._restart_policy(run, done)
        if policy is not None:
            counted = counter(policy) if run.counted is None else run.counted
            follows = _Next(run.launch, done.error, run.first)
            self._restarts.want(run.name, policy, counted, follows)
            self._answer(run.name)
        else:
            self._give_up(run.name, done.error)

    def _log_end(self, done: TaskDone) -> None:
        """Log how a run ended: a warning if it failed, else at debug."""
        error, run = done.error, self._runs.get(done.task_id)
        # Another task's StoppedError, raised by its run, fails it
        failed = run is not None and run.task.state is TaskState.FAILED
        own_stop = isinstance(error, StoppedError) and not failed
        extra: dict[str, Any] = {"service": done.name, "task_id": done.task_id}
        if error is not None and not own_stop:
            extra["exception"] = error
        if done.overdue is not None:
            self._lg.debug("lost service ended", extra=extra)
        elif error is None:
            self._lg.debug("service ended", extra=extra)
        elif own_stop:
            # Taken, and let go to start
            started = run is not None and run.go is None and not run.refused
            message = "service stopped" if started else "service never started"
            self._lg.debug(message, extra=extra)
        elif isinstance(error, TaskLostError) and error.task_id == done.task_id:
            self._lg.debug("service lost", extra=extra)  # the runtime warns of it
        else:
            self._lg.warning("service failed", extra=extra)

    def _drop(self, task_id: int) -> tuple[_Run | None, bool]:
        """Drop the run of *task_id*, and its name unless a later run has it:
        the run, if there was one, and whether it had the name."""
        with self._lock:
            run = self._runs.pop(task_id, None)
            named = run is not None and self._names.get(run.name) == task_id
            if run is not None and named:
                del self._names[run.name]
        return run, named

    def expire(self, now: float) -> float | None:
        """Spawn the restarts due by *now*; the next one due, if any."""
        return None if self._stopping else self._restart(now)

    def remove(self, msg: Remove) -> None:
        """End service *msg.name* for good, and answer with the run cancelled."""
        msg.reply.answer(self._remove(msg.name, msg.timeout))

    def retired(self, msg: Retired) -> None:
        """The service of *msg* ends for good: the run that says so is not
        restarted; if it has ended, its restart is dropped, or cancelled if it
        runs already."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            run.removed = True  # not cancelled: it ends in its own time
            return
        first = self._first(msg.name)
        # Its service still: ids grow, and a name is one service's at a time
        if first is not None and first <= msg.task_id:
            self._remove(msg.name, None)

    def _remove(self, name: str, timeout: float | None) -> Task | None:
        """End service *name* for good: cancel its run as
        Task.cancel(*timeout*) does, or drop its restart. The run, if any."""
        holder = self._names.get(name)
        if holder is not None:  # its task may have ended, its end yet to come
            self._runs[holder].removed = True
            task = self._scope.task(holder)
            if task is not None:
                task.cancel(timeout)
            return task
        dropped = self._restarts.drop(name)
        if dropped is not None:
            self._give_up(name, dropped.error)
        return None

    def _first(self, name: str) -> int | None:
        """The task id *name* was spawned with, if it runs or its restart is due."""
        holder = self._names.get(name)
        if holder is not None:
            return self._runs[holder].first
        due = self._restarts.payload(name)
        return None if due is None else due.first

    def current(self, msg: Current) -> None:
        """Answer *msg*, at once or once its next run is spawned or none will be."""
        self._lookups.add(msg.name, msg.after, msg.reply)
        self._answer(msg.name)

    def forget(self, msg: Forget) -> None:
        """Drop the lookup of *msg*, its caller gone."""
        self._lookups.forget(msg.name, msg.reply)

    def stop_restarts(self) -> None:
        """Restart nothing from now on; those waiting on a restart fail."""
        self.stop_starts()  # no cancel has, if no service ran
        for name, follows in self._restarts.cancel():
            self._give_up(name, follows.error)
        for name in self._lookups.names():
            self._answer(name)

    def close_lookups(self) -> None:
        """Answer each lookup still waiting with None: no run follows."""
        self._lookups.close()

    def running(self) -> bool:
        """True while a run taken has not ended."""
        return bool(self._runs)

    def _restart_policy(self, run: _Run, done: TaskDone) -> RestartPolicy | None:
        """*run*'s restart policy if it restarts after its end, *done*, else None."""
        policy = run.launch.restart
        if policy is None or self._stopping or run.refused or run.removed:
            return None
        if done.cancelled:  # though it may have returned, or raised its own
            return None
        error = done.error
        # A SetupError, its own or that of a service it ran, stands for its cause
        raised = error.__cause__ if isinstance(error, SetupError) else error
        if isinstance(raised, (StoppedError, TaskLostError)):
            return None
        return policy if error is not None or policy.on == "always" else None

    def _restart(self, now: float) -> float | None:
        """Schedule each restart wanted, spawn each due; the next due, if any."""
        self._schedule(now)
        for name, counted, follows in self._restarts.due(now):
            self._run_again(name, counted, follows)
        self._schedule(now)  # those a factory failed, counted as failed runs
        return self._restarts.next_due()

    def _schedule(self, now: float) -> None:
        """Schedule each restart wanted; give up on those past the limit."""
        for name, follows in self._restarts.schedule(now):
            self._lg.warning(
                "service not restarted: restart limit", extra={"service": name}
            )
            self._give_up(name, follows.error)

    def _run_again(self, name: str, counted: deque[float], follows: _Next) -> None:
        """Spawn the next run of *name*, its restart *follows* due."""
        launch = follows.launch
        try:
            follows = follows._replace(launch=_remade(launch))
        except Exception as e:
            self._lg.warning(
                "service factory failed", extra={"service": name, "exception": e}
            )
            assert launch.restart is not None, "restarted by its policy"
            again = follows._replace(error=e)
            self._restarts.want(name, launch.restart, counted, again)
            return
        # A factory's, unchecked
        made = getattr(follows.launch.service, "name", None)
        if made != name:
            self._lg.warning(
                "service not restarted: factory made another",
                extra={"service": name, "made": made},
            )
            self._give_up(name, follows.error)
            return
        self._spawn_again(name, counted, follows)

    def _spawn_again(self, name: str, counted: deque[float], follows: _Next) -> None:
        """Spawn the next run of *name*, *counted* passed on to it; give up if
        refused."""
        error = follows.error
        try:
            msg = self._respawn(follows.launch)
        # The Services is closing, or a factory's object cannot run
        except Exception as e:
            self._lg.warning(
                "service not restarted", extra={"service": name, "exception": e}
            )
            # The last run's error, as wherever a restart is given up; the
            # refusal stands in for a run that returned
            self._give_up(name, e if error is None else error)
            return
        if self.spawned(msg):
            run = self._runs[msg.task_id]
            run.counted, run.first = counted, follows.first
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
        """Let *task_id*'s task go if held and its dependencies are ready; once
        stopping no more, as its stop is on its way."""
        run = self._runs[task_id]
        go = run.go
        if go is None or self._stopping:
            return
        if not all(map(self._is_ready, run.depends_on)):
            return
        self._unhold(task_id, run)
        go.settle(None)

    def _fail_waiting(self, name: str, cause: BaseException | None) -> None:
        """Refuse each run held for *name*, which ended by *cause*."""
        for task_id in self._held.on(name):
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
        self._held.let_go(task_id, run.depends_on)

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
            holder = self._holder(dep)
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
