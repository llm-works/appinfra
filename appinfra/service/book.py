# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager keeps of its runs: names, dependencies, holds,
start deadlines, restarts and lookups."""

from __future__ import annotations

import dataclasses
import graphlib
import heapq
import math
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
    Forget,
    Launch,
    Readiness,
    Ready,
    Remove,
    Spawned,
    Started,
    Stopped,
    TimedOut,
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
    started: bool = False  # its run has begun, on a worker if it went to one
    late: bool = False  # stopped for not being ready in time: a failure
    refused: bool = False  # stopped before it started: never restarted
    removed: bool = False  # its service removed: never restarted
    kill_at: float | None = None  # removed: when it is killed unless ended
    stopped: bool = False  # it ended with its stop set: never restarted
    # The restarts counted before it, passed on from run to run of one spawn
    counted: deque[float] | None = None


class Book:
    """The state of a Services' runs, read and written by its manager alone;
    it spawns their restarts."""

    def __init__(
        self, lg: Logger, scope: Scope[Any], start_timeout: float, respawn: Respawn
    ) -> None:
        self._lg = lg
        self._scope = scope
        self._start_timeout = start_timeout
        self._respawn = respawn
        self._restarts: Restarts[_Next] = Restarts()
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
        # A heap of (time, task id): when each removed run is killed; an entry
        # of one ended, or of a kill time since brought forward, is skipped there
        self._kills: list[tuple[float, int]] = []

    def spawned(self, msg: Spawned, now: float) -> bool:
        """Take *msg*'s task under its name, held for its dependencies; or
        refuse it. True if taken."""
        if self._scope.task(msg.task_id) is None:
            return False  # it has ended: cancelled while pending, say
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
        for name in msg.depends_on:
            self._waiting.setdefault(name, set()).add(msg.task_id)
        self._release(msg.task_id)
        if run.go is not None:
            due = now + self._start_timeout
            heapq.heappush(self._missing_due, (due, msg.task_id))
        self._answer(msg.name)
        return True

    def started(self, msg: Started, now: float) -> None:
        """The run of *msg* has begun: its start deadline runs from *now*."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            run.started = True
            heapq.heappush(self._due, (now + self._start_timeout, msg.task_id))

    def ready(self, msg: Ready) -> None:
        """The run of *msg* is ready, unless past its deadline: let go those held for it."""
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
        if policy is not None and policy.window is None:
            run.counted = None  # restarts in a row count from 0 again
        if not self._is_ready(run.name):
            return
        for task_id in list(self._waiting.get(run.name, ())):
            self._release(task_id)

    def stopped(self, msg: Stopped) -> None:
        """The run of *msg* ended with its stop set, though it may have returned."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            run.stopped = True

    def ended(self, done: TaskDone) -> None:
        """The task of *done* has ended: free its name, restart it or fail those held for it."""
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
                counted = counter(policy) if run.counted is None else run.counted
                self._restarts.want(run.name, policy, counted, (run.launch, done.error))
                self._answer(run.name)
            else:
                self._give_up(run.name, done.error)

    def expire(self, now: float) -> float | None:
        """Act on the restarts, deadlines and holds due by *now*; the next due, if any."""
        # Restarts first: the deadlines of a run they spawn count here too
        dues = (
            self._restart(now),
            self._stop_late(now),
            self._log_missing(now),
            self._kill_removed(now),
        )
        return min((due for due in dues if due is not None), default=None)

    def remove(self, msg: Remove, now: float) -> None:
        """End service *msg.name* for good: cancel its run, killed past
        *msg.timeout* from *now*, or drop its restart."""
        holder = self._names.get(msg.name)
        if holder is not None:  # its task may have ended, its end yet to come
            run = self._runs[holder]
            run.removed = True
            task = self._scope.task(holder)
            if task is not None:
                task.cancel()
                at = now + msg.timeout
                if run.kill_at is None or at < run.kill_at:  # the earlier holds
                    run.kill_at = at
                    heapq.heappush(self._kills, (at, holder))
            msg.reply.answer(task)
            return
        dropped = self._restarts.drop(msg.name)
        if dropped is not None:
            self._give_up(msg.name, dropped[1])
        msg.reply.answer(None)

    def current(self, msg: Current) -> None:
        """Answer *msg*, at once or once its next run is spawned or none will be."""
        self._lookups.setdefault(msg.name, []).append((msg.after, msg.reply))
        self._answer(msg.name)

    def forget(self, msg: Forget) -> None:
        """Drop the lookup of *msg*, its caller gone."""
        waiting = self._lookups.get(msg.name, [])
        left = [entry for entry in waiting if entry[1] is not msg.reply]
        if left:
            self._lookups[msg.name] = left
        else:
            self._lookups.pop(msg.name, None)

    def stop_restarts(self) -> None:
        """Restart nothing from now on; those waiting on a restart fail."""
        self._stopping = True
        for name, (_, error) in self._restarts.cancel():
            self._give_up(name, error)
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
        """*run*'s restart policy if it restarts after an end with *error*, else None."""
        policy = run.launch.restart
        if policy is None or self._stopping or run.refused or run.removed:
            return None
        if isinstance(error, TaskLostError):
            return None
        if run.late:
            return policy  # a failure to start, though its stop ended it
        if run.stopped or isinstance(error, StoppedError):
            return None
        return policy if error is not None or policy.on == "always" else None

    def _restart(self, now: float) -> float | None:
        """Schedule each restart wanted, spawn each due; the next due, if any."""
        self._schedule(now)
        for name, counted, (launch, error) in self._restarts.due(now):
            self._run_again(name, counted, launch, error, now)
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
        now: float,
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
        self._spawn_again(name, counted, launch, error, now)

    def _spawn_again(
        self,
        name: str,
        counted: deque[float],
        launch: Launch,
        error: BaseException | None,
        now: float,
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
        if self.spawned(msg, now):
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
        """The runs taken, by task id, each after those depending on it."""
        users: dict[int, set[int]] = {task_id: set() for task_id in self._runs}
        for task_id, run in self._runs.items():
            for name in run.depends_on:
                used = self._names.get(name)
                # One removed was cancelled already: it waits for none of its users
                if used is not None and not self._runs[used].removed:
                    users[used].add(task_id)
        order = graphlib.TopologicalSorter(users)
        order.prepare()  # no cycle: a spawn closing one is refused
        return order

    def kill_times(self) -> dict[int, float]:
        """Per removed run not ended, by task id, when it is killed."""
        return {
            task_id: run.kill_at
            for task_id, run in self._runs.items()
            if run.kill_at is not None
        }

    def heights(self) -> dict[int, int]:
        """Per run taken, by task id, the levels of runs it depends on: 0 for none."""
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
        """Let *task_id*'s task go if held and its dependencies are ready."""
        run = self._runs[task_id]
        go = run.go
        if go is None or not all(map(self._is_ready, run.depends_on)):
            return
        self._unhold(task_id, run)
        go.settle(None)

    def _log_missing(self, now: float) -> float | None:
        """Log once each run held too long on services not started; the next time."""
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

    def _kill_removed(self, now: float) -> float | None:
        """Kill each removed run not ended by its kill time; the next one, if any."""
        while self._kills:
            at, task_id = self._kills[0]
            run = self._runs.get(task_id)
            if run is None or run.kill_at != at:
                heapq.heappop(self._kills)  # ended, or due earlier
            elif at > now:
                return at
            else:
                heapq.heappop(self._kills)
                task = self._scope.task(task_id)
                if task is not None:
                    task.kill()
        return None

    def _not_started(self, name: str) -> bool:
        """True if no run holds *name* nor a restart of it is due, or its run
        was let go and has not started."""
        # One started has its own deadline, and its end fails those waiting;
        # one held is logged for what it waits on itself
        holder = self._names.get(name)
        if holder is None:
            return not self._restarts.pending(name)
        run = self._runs[holder]
        return run.go is None and not run.started

    def _fail_waiting(self, name: str, cause: BaseException | None) -> None:
        """Refuse each run held for *name*, which ended by *cause*."""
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
        """True if the run holding *name* was let go, is ready and is alive."""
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

    def _expire(self, task_id: int, ready: Readiness) -> None:
        """Stop the run of *task_id* as late, unless ready or ended first."""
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
        task.cancel(math.inf)  # a service ends its start in its own time


def _remade(launch: Launch) -> Launch:
    """*launch*, with a service its factory made if it has one."""
    if launch.make is None:
        return launch
    return dataclasses.replace(launch, service=launch.make())


def _lost(ready: Readiness) -> bool:
    """True if *ready*, settled, was failed: a settle lost on its way."""
    try:
        ready.wait(0)
    except Exception:
        return True
    return False
