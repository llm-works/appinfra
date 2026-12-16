# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps of its runs: names, dependencies, holds and
start deadlines, and the dependency graph its stop is ordered by."""

from __future__ import annotations

import graphlib
import heapq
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
    Launch,
    Readiness,
    Ready,
    Spawned,
    Started,
    TimedOut,
)
from .restart import RestartPolicy, Restarts

# Spawns a service's next run, as Services.spawn() does: its Spawned
Respawn = Callable[[Launch], Spawned]


@dataclass(slots=True)
class _Run:
    """A service's task the manager took; *go* while it is held pending."""

    name: str
    depends_on: tuple[str, ...]
    ready: Readiness
    go: Promise[None] | None
    launch: Launch  # what a restart spawns again
    started: bool = False  # its run has begun, on a worker if it went to one
    late: bool = False  # stopped for not being ready in time: a failure
    refused: bool = False  # stopped before it started: never restarted


class Book:
    """The state of a Services' runs, read and written by its manager alone."""

    def __init__(
        self, lg: Logger, scope: Scope[Any], start_timeout: float, respawn: Respawn
    ) -> None:
        self._lg = lg
        self._scope = scope
        self._start_timeout = start_timeout
        self._respawn = respawn
        self._restarts = Restarts()
        self._runs_ended: dict[str, Launch] = {}  # per name to restart, its last
        self._stopping = False  # no restart from now on
        # Per name, the lookups waiting for its next run: (after, reply)
        self._lookups: dict[str, list[tuple[int | None, ChanReply[Task | None]]]] = {}
        self._runs: dict[int, _Run] = {}  # each run taken, by task id
        self._names: dict[str, int] = {}  # the task id holding each name
        # The held runs, by task id, under each name they depend on
        self._waiting: dict[str, set[int]] = {}
        # A heap of (deadline, task id): when each run started is to be ready;
        # an entry of one ready or ended is skipped there
        self._due: list[tuple[float, int]] = []
        # A heap of (time, task id): when each held run is checked for services
        # not started; an entry of one let go or ended is skipped there
        self._missing_due: list[tuple[float, int]] = []

    def spawned(self, msg: Spawned, now: float) -> None:
        """Take *msg*'s task under its name, held until what it depends on is
        ready, and logged if a start timeout from *now* it still waits on a
        service not started; or refuse it: the name is held, or it closes a
        cycle."""
        if self._scope.task(msg.task_id) is None:
            return  # it has ended: cancelled while pending, say
        if self._holder(msg.name) is not None:
            self._refuse(msg, DuplicateServiceError(msg.name), "duplicate service name")
            return
        cycle = self._cycle(msg.name, msg.depends_on)
        if cycle is not None:
            # Never taken: those waiting on its name wait on, as for one not spawned
            self._refuse(msg, DependencyCycleError(cycle), "service dependency cycle")
            return
        self._names[msg.name] = msg.task_id
        run = _Run(msg.name, msg.depends_on, msg.ready, msg.go, msg.launch)
        self._runs[msg.task_id] = run
        for name in msg.depends_on:
            self._waiting.setdefault(name, set()).add(msg.task_id)
        self._release(msg.task_id)
        if run.go is not None:
            due = now + self._start_timeout
            heapq.heappush(self._missing_due, (due, msg.task_id))
        self._answer(msg.name)

    def started(self, msg: Started, now: float) -> None:
        """The run of *msg* has begun: its start deadline runs from *now*."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            run.started = True
            heapq.heappush(self._due, (now + self._start_timeout, msg.task_id))

    def ready(self, msg: Ready) -> None:
        """The run of *msg* announced itself ready: let go the runs held for
        it. One past its deadline stays not ready."""
        run = self._runs.get(msg.task_id)
        if run is None:
            return  # ended, and its end taken
        # Settled by the run too, on its way here: the first one counts
        run.ready.settle(None)
        try:
            if run.ready.wait(0) is not None:
                return  # past its deadline
        except Exception:  # a settle lost on its way: its deadline stops it
            return
        run.ready = READY  # its own is the handle's to keep, not the book's
        policy = run.launch.restart
        if policy is not None:
            self._restarts.ready(run.name, policy)
        if not self._is_ready(run.name):
            return
        for task_id in list(self._waiting.get(run.name, ())):
            self._release(task_id)

    def ended(self, done: TaskDone) -> None:
        """The task of *done* has ended: its name is free, and the runs held
        for it fail, unless a successor holds the name by now."""
        if done.overdue is not None:
            return  # a lost task's second end: the first one counted
        run = self._runs.pop(done.task_id, None)
        if run is None:
            return
        if run.go is not None:
            self._unhold(done.task_id, run)
        if self._names.get(run.name) == done.task_id:
            del self._names[run.name]
            policy = self._restart_policy(run, done.error)
            if policy is not None:
                self._restarts.want(run.name, policy)
                self._runs_ended[run.name] = run.launch
            else:
                self._fail_waiting(run.name, done.error)
            self._answer(run.name)

    def expire(self, now: float) -> float | None:
        """Stop each run not ready by its deadline, log each held past its
        start timeout on a service not started, and spawn each restart due;
        the next time due, if any."""
        dues = (self._stop_late(now), self._log_missing(now), self._restart(now))
        return min((due for due in dues if due is not None), default=None)

    def current(self, msg: Current) -> None:
        """Answer *msg* with the run holding its name: at once, or once the
        run after *msg.after* is spawned, or none will be."""
        self._lookups.setdefault(msg.name, []).append((msg.after, msg.reply))
        self._answer(msg.name)

    def stop(self) -> None:
        """Restart nothing from now on; those waiting on a restart fail."""
        self._stopping = True
        for name in self._restarts.cancel():
            self._runs_ended.pop(name, None)
            self._fail_waiting(name, None)
            self._answer(name)
        for name in list(self._lookups):
            self._answer(name)

    def closed(self) -> None:
        """The manager has stopped: no run follows any lookup still waiting."""
        for waiting in self._lookups.values():
            for _, reply in waiting:
                reply.answer(None)
        self._lookups.clear()

    def _restart_policy(
        self, run: _Run, error: BaseException | None
    ) -> RestartPolicy | None:
        """The policy of *run*'s service if it restarts it after it ended with
        *error*: never after a stop, a refusal or a loss."""
        policy = run.launch.restart
        if policy is None or self._stopping or run.refused:
            return None
        if isinstance(error, TaskLostError):
            return None
        if run.late:
            return policy  # a failure to start, though its stop ended it
        if isinstance(error, StoppedError):
            return None
        return policy if error is not None or policy.on == "always" else None

    def _restart(self, now: float) -> float | None:
        """Time each restart wanted, spawn each due; the next due, if any."""
        for name in self._restarts.time(now):
            self._lg.warning(
                "service not restarted: restart limit", extra={"service": name}
            )
            self._fail_waiting(name, None)
            self._runs_ended.pop(name, None)
            self._answer(name)
        for name in self._restarts.due(now):
            launch = self._runs_ended.pop(name)
            try:
                msg = self._respawn(launch)
            except Exception as e:  # the Services is closing
                self._lg.warning(
                    "service not restarted", extra={"service": name, "exception": e}
                )
                self._fail_waiting(name, e)
                self._answer(name)
                continue
            self._lg.info("service restarted", extra={"service": name})
            self.spawned(msg, now)
        return self._restarts.next_due()

    def _answer(self, name: str) -> None:
        """Answer the lookups of *name* that its runs can answer now."""
        waiting = self._lookups.pop(name, [])
        left = []
        for after, reply in waiting:
            holder = self._names.get(name)
            task = None if holder is None else self._scope.task(holder)
            if task is not None and holder != after:
                reply.answer(task)
            elif holder is None and not self._restarts.pending(name):
                reply.answer(None)  # none holds it, and none will
            else:
                left.append((after, reply))  # its end, or its restart, to come
        if left:
            self._lookups[name] = left

    def stop_order(self) -> graphlib.TopologicalSorter[int]:
        """The runs taken, by task id, in the order to stop them: each once
        every run depending on it has ended."""
        users: dict[int, set[int]] = {task_id: set() for task_id in self._runs}
        for task_id, run in self._runs.items():
            for name in run.depends_on:
                used = self._names.get(name)
                if used is not None:
                    users[used].add(task_id)
        order = graphlib.TopologicalSorter(users)
        order.prepare()  # no cycle: a spawn closing one is refused
        return order

    def heights(self) -> dict[int, int]:
        """Each run taken, by task id, and how many levels of runs it depends
        on lie below it: 0 for one that depends on none."""
        used: dict[int, set[int]] = {}
        for task_id, run in self._runs.items():
            names = (self._names.get(n) for n in run.depends_on)
            used[task_id] = {u for u in names if u is not None}
        # Those it depends on first, without recursion: a chain of any depth
        heights: dict[int, int] = {}
        for task_id in graphlib.TopologicalSorter(used).static_order():
            heights[task_id] = 1 + max((heights[u] for u in used[task_id]), default=-1)
        return heights

    def _stop_late(self, now: float) -> float | None:
        """Stop each run not ready by its deadline; the next deadline, if any."""
        while self._due:
            due, task_id = self._due[0]
            run = self._runs.get(task_id)
            if run is None or (run.ready.is_settled() and not _lost(run.ready)):
                heapq.heappop(self._due)  # over, or ready in time
            elif due > now:
                return due
            else:
                heapq.heappop(self._due)
                self._expire(task_id, run.ready)
        return None

    def _refuse(self, msg: Spawned, error: Exception, message: str) -> None:
        """Stop *msg*'s task before it starts: its readiness tells *error*."""
        self._lg.warning(message, extra={"service": msg.name, "exception": error})
        msg.ready.fail(error)
        msg.go.fail(error)  # its gate stops the task

    def _release(self, task_id: int) -> None:
        """Let *task_id*'s task go if it is held and each service it depends on
        is ready."""
        run = self._runs[task_id]
        go = run.go
        if go is None or not all(map(self._is_ready, run.depends_on)):
            return
        self._unhold(task_id, run)
        go.settle(None)

    def _log_missing(self, now: float) -> float | None:
        """Log, once, each run still held past its time on services not
        started; the next time, if any."""
        while self._missing_due:
            due, task_id = self._missing_due[0]
            run = self._runs.get(task_id)
            if run is None or run.go is None:
                heapq.heappop(self._missing_due)  # ended, or let go
            elif due > now:
                return due
            else:
                heapq.heappop(self._missing_due)
                missing = [n for n in run.depends_on if self._not_started(n)]
                if missing:
                    self._lg.warning(
                        "service waiting on services not started",
                        extra={"service": run.name, "waiting_on": missing},
                    )
        return None

    def _not_started(self, name: str) -> bool:
        """True if no run holds *name*, or its run was let go and has not
        started: not spawned, refused, or waiting for a worker."""
        # One started has its own deadline, and its end fails those waiting;
        # one held is logged for what it waits on itself
        holder = self._names.get(name)
        if holder is None:
            return True
        run = self._runs[holder]
        return run.go is None and not run.started

    def _fail_waiting(self, name: str, cause: BaseException | None) -> None:
        """Stop each run held for *name* before it starts: that one ended, and
        *cause* tells how."""
        for task_id in sorted(self._waiting.get(name, ())):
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
        for name in run.depends_on:
            waiting = self._waiting.get(name)
            if waiting is not None:
                waiting.discard(task_id)
                if not waiting:
                    del self._waiting[name]

    def _holder(self, name: str) -> int | None:
        """The task id of the run holding *name*, if its task is alive."""
        # One ended whose end is yet to come here frees the name: a caller
        # that saw it end may spawn its successor at once
        holder = self._names.get(name)
        if holder is None or self._scope.task(holder) is None:
            return None
        return holder

    def _is_ready(self, name: str) -> bool:
        """True if the run holding *name* was let go, is ready and its task is
        alive."""
        # Alive by the scope, which knows an end before its TaskDone is taken
        # here: a run let go must find those it depends on running
        holder = self._holder(name)
        if holder is None:
            return False
        run = self._runs[holder]
        if run.go is not None or not run.ready.is_settled():
            return False
        try:
            return run.ready.wait(0) is None
        except Exception:  # a settle lost on its way: not ready
            return False

    def _cycle(self, name: str, depends_on: tuple[str, ...]) -> list[str] | None:
        """The names on a dependency cycle *name* would close, from it back to
        it; None if it closes none."""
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

    def _expire(self, task_id: int, ready: Readiness) -> None:
        """Stop the run of *task_id*, unless its ready() settles *ready* first
        or its task has ended: then its end tells why it was not ready."""
        # A task is marked ended before its TaskDone is sent: one still queued
        # on the ends, or on its way, finds it gone here
        task = self._scope.task(task_id)
        if task is None:
            return
        ready.settle(TimedOut(self._start_timeout))
        name = self._runs[task_id].name
        try:
            if not isinstance(ready.wait(0), TimedOut):
                return  # it came just before
        except Exception as e:  # a settle lost on its way: never ready here
            self._lg.warning(
                "service readiness lost", extra={"service": name, "exception": e}
            )
        else:
            self._lg.warning("service not ready in time", extra={"service": name})
        self._runs[task_id].late = True
        task.cancel()


def _lost(ready: Readiness) -> bool:
    """True if *ready*, settled, was failed: a settle lost on its way."""
    try:
        ready.wait(0)
    except Exception:
        return True
    return False
