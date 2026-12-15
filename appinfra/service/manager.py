# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager of a Services: the one owner of its services' names, their
dependencies and start deadlines.

A service's task is spawned pending, behind a go Promise (runtime After),
and its spawn is told to the manager: it lets the task go under its name
once each service it depends on is ready, or refuses it, which stops it
before it starts. A pending task holds no worker. The run tells the manager
as it starts, and as it is ready; past the start deadline the manager
settles its readiness instead, and stops it. A TaskDone ends a run. The
stop takes the services down in reverse dependency order.
"""

from __future__ import annotations

import graphlib
import heapq
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..log import Logger
from ..runtime import (
    Chan,
    ChanRecv,
    Promise,
    Scope,
    StoppedError,
    StopSignal,
    TaskDone,
    select,
)
from .config import Config
from .errors import DependencyCycleError, DependencyError, DuplicateServiceError


@dataclass(frozen=True)
class TimedOut:
    """A run not ready within its start timeout, *timeout* seconds."""

    timeout: float


# A run's readiness: None once the service is ready; else TimedOut, or failed
# with a refusal error
Readiness = Promise[TimedOut | None]


@dataclass(frozen=True)
class Spawned:
    """A service's task, *task_id*, was spawned under *name*, pending until
    *go* is settled: once each service named in *depends_on* is ready.
    *ready* is its readiness."""

    task_id: int
    name: str
    depends_on: tuple[str, ...]
    go: Promise[None]
    ready: Readiness


@dataclass(frozen=True)
class Started:
    """The run of task *task_id* has begun: its start deadline runs from now."""

    task_id: int


@dataclass(frozen=True)
class Ready:
    """The service of task *task_id* announced itself ready."""

    task_id: int


# What the manager is told: by a spawn, and by a service's run
Message = Spawned | Started | Ready


@dataclass
class _Run:
    """A service's task the manager took; *go* while it is held pending."""

    name: str
    depends_on: tuple[str, ...]
    ready: Readiness
    go: Promise[None] | None


class Book:
    """The state of a Services' runs, read and written by its manager alone."""

    def __init__(self, lg: Logger, scope: Scope[Any], start_timeout: float) -> None:
        self._lg = lg
        self._scope = scope
        self._start_timeout = start_timeout
        self._runs: dict[int, _Run] = {}  # each run taken, by task id
        self._names: dict[str, int] = {}  # the task id holding each name
        # The held runs, by task id, under each name they depend on
        self._waiting: dict[str, set[int]] = {}
        # A heap of (deadline, task id, readiness): the task id is unique, so
        # a readiness is never compared
        self._due: list[tuple[float, int, Readiness]] = []
        # A heap of (time, task id): when a run still held is logged
        self._held: list[tuple[float, int]] = []

    def spawned(self, msg: Spawned, now: float) -> None:
        """Take *msg*'s task under its name, held until what it depends on is
        ready, and logged if still held a start timeout from *now*; or refuse
        it: the name is held, or it closes a cycle."""
        if self._scope.task(msg.task_id) is None:
            return  # it has ended: cancelled while pending, say
        if self._holder(msg.name) is not None:
            self._refuse(msg, DuplicateServiceError(msg.name), "duplicate service name")
            return
        cycle = self._cycle(msg.name, msg.depends_on)
        if cycle is not None:
            error = DependencyCycleError(cycle)
            self._refuse(msg, error, "service dependency cycle")
            self._fail_waiting(msg.name, error)
            return
        self._names[msg.name] = msg.task_id
        run = _Run(msg.name, msg.depends_on, msg.ready, msg.go)
        self._runs[msg.task_id] = run
        for name in msg.depends_on:
            self._waiting.setdefault(name, set()).add(msg.task_id)
        self._release(msg.task_id)
        if run.go is not None:
            heapq.heappush(self._held, (now + self._start_timeout, msg.task_id))

    def started(self, msg: Started, now: float) -> None:
        """The run of *msg* has begun: its start deadline runs from *now*."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            heapq.heappush(
                self._due, (now + self._start_timeout, msg.task_id, run.ready)
            )

    def ready(self, msg: Ready) -> None:
        """The run of *msg* announced itself ready: let go the runs held for
        it. One past its deadline stays not ready."""
        run = self._runs.get(msg.task_id)
        if run is None:
            return  # ended, and its end taken
        # Settled by the run too, on its way here: the first one counts
        run.ready.settle(None)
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
            self._fail_waiting(run.name, done.error)

    def expire(self, now: float) -> float | None:
        """Stop each run not ready by its deadline, and log each held past its
        start timeout; the next time due, if any."""
        dues = (self._stop_late(now), self._log_held(now))
        return min((due for due in dues if due is not None), default=None)

    def _stop_late(self, now: float) -> float | None:
        """Stop each run not ready by its deadline; the next deadline, if any."""
        while self._due:
            due, task_id, ready = self._due[0]
            if task_id not in self._runs or ready.is_settled():
                heapq.heappop(self._due)  # over, or ready in time
            elif due > now:
                return due
            else:
                heapq.heappop(self._due)
                self._expire(task_id, ready)
        return None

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
        memo: dict[int, int] = {}

        def height(task_id: int) -> int:
            if task_id not in memo:
                used = (self._names.get(n) for n in self._runs[task_id].depends_on)
                below = (height(u) for u in used if u is not None)
                memo[task_id] = 1 + max(below, default=-1)
            return memo[task_id]

        return {task_id: height(task_id) for task_id in self._runs}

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

    def _log_held(self, now: float) -> float | None:
        """Log, once, each run still held past its time; the next time, if any."""
        while self._held:
            due, task_id = self._held[0]
            run = self._runs.get(task_id)
            if run is None or run.go is None:
                heapq.heappop(self._held)  # ended, or let go
            elif due > now:
                return due
            else:
                heapq.heappop(self._held)
                waiting_on = [n for n in run.depends_on if not self._is_ready(n)]
                self._lg.warning(
                    "service waiting on its dependencies",
                    extra={"service": run.name, "waiting_on": waiting_on},
                )
        return None

    def _fail_waiting(self, name: str, cause: BaseException | None) -> None:
        """Stop each run held for *name* before it starts: that one ended, or
        was refused, and *cause* tells how."""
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
        """True if the service *name* runs, let go and ready."""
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
        if not isinstance(ready.wait(0), TimedOut):
            return  # it came just before
        self._lg.warning(
            "service not ready in time", extra={"service": self._runs[task_id].name}
        )
        task.cancel()


def manage(
    lg: Logger,
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    scope: Scope[Any],
    config: Config,
    stop: StopSignal,
) -> None:
    """Serve *inbox* and *ends* until *stop*, then stop the services in
    reverse dependency order within the stop timeout, each killed past its
    share of it. A task whose spawn is not taken by then, pending, is stopped
    as the scope closes."""
    book = Book(lg, scope, config.start_timeout)
    try:
        _serve(book, inbox, ends, stop)
    finally:
        inbox.close()  # a spawn from now on is refused
        _stop_all(book, ends, scope, config.stop_timeout)


def _serve(
    book: Book, inbox: Chan[Message], ends: Chan[TaskDone], stop: StopSignal
) -> None:
    """Take messages and ends, and stop runs past their deadline, until *stop*."""
    cases = (ChanRecv(inbox), ChanRecv(ends))
    while True:
        now = time.monotonic()
        due = book.expire(now)
        timeout = None if due is None else max(0.0, due - now)
        try:
            _, value = select(*cases, timeout=timeout, stop=stop)
        except TimeoutError:
            continue
        except StoppedError:
            return
        _take(book, value, inbox, time.monotonic())


def _take(
    book: Book, value: Message | TaskDone, inbox: Chan[Message], now: float
) -> None:
    """Take *value*, a message or an end, into *book*. Before an end, the
    messages buffered by then: its task's are among them, as they were sent
    before it ended."""
    if isinstance(value, TaskDone):
        while True:
            try:
                _take_message(book, inbox.recv(timeout=0), now)
            except TimeoutError:
                break
        book.ended(value)
    else:
        _take_message(book, value, now)


def _take_message(book: Book, msg: Message, now: float) -> None:
    """Take a spawn, a start or a readiness into *book*."""
    if isinstance(msg, Spawned):
        book.spawned(msg, now)
    elif isinstance(msg, Started):
        book.started(msg, now)
    else:
        book.ready(msg)


def _stop_all(
    book: Book, ends: Chan[TaskDone], scope: Scope[Any], timeout: float
) -> None:
    """Stop the services in dependency order within *timeout* seconds, then
    close the scope with what is left of them: its close stops the rest, a
    spawn not taken or a task a run spawned, and kills what outlasts it,
    whatever the ordered stop raised."""
    deadline = time.monotonic() + timeout
    with scope:  # made with no timeout of its own: leaving kills what is left
        try:
            _stop_in_order(
                book,
                scope,
                deadline,
                lambda wait: ends.recv(timeout=wait),
                time.monotonic,
            )
        finally:
            scope.close(max(0.0, deadline - time.monotonic()))


def _stop_in_order(
    book: Book,
    scope: Scope[Any],
    deadline: float,
    recv: Callable[[float], TaskDone],
    clock: Callable[[], float],
) -> None:
    """Cancel each run taken once every run depending on it has ended, and
    kill it once it has had its share of the time left to *deadline*: an
    equal one with each level of runs it depends on, all of it for one that
    depends on none. A kill counts as its end. *recv* takes the next end
    within a timeout; *clock* tells the time."""
    order = book.stop_order()
    heights = book.heights()
    due: dict[int, float] = {}  # cancelled, by task id: when to kill it
    while order.is_active():
        now = clock()
        left = max(0.0, deadline - now)
        shares = {task_id: left / (h + 1) for task_id, h in heights.items()}
        if _cancel_ready(order, scope, due, shares, now) or _kill_due(
            order, scope, due, now
        ):
            continue  # one is done: what it used may be next
        if not due:
            return  # nothing to wait for: cannot happen without a cycle
        try:
            done = recv(max(0.0, min(due.values()) - now))
        except TimeoutError:
            continue
        book.ended(done)
        if due.pop(done.task_id, None) is not None:
            order.done(done.task_id)


def _cancel_ready(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: dict[int, float],
    shares: dict[int, float],
    now: float,
) -> bool:
    """Cancel each run *order* has ready to stop, due to be killed once its
    share of the time left has passed; True if one of them had ended already,
    and is done in *order*."""
    freed = False
    for task_id in order.get_ready():
        task = scope.task(task_id)
        if task is None:  # ended: its end, if still to come, is not waited for
            order.done(task_id)
            freed = True
        else:
            due[task_id] = now + shares[task_id]
            task.cancel()
    return freed


def _kill_due(
    order: graphlib.TopologicalSorter[int],
    scope: Scope[Any],
    due: dict[int, float],
    now: float,
) -> bool:
    """Kill each run past its share, and have it done in *order*; True if
    one was."""
    over = [task_id for task_id, at in due.items() if at <= now]
    for task_id in over:
        del due[task_id]
        task = scope.task(task_id)
        if task is not None:
            task.kill()
        order.done(task_id)
    return bool(over)
