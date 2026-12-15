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
from .errors import DependencyCycleError, DuplicateServiceError


@dataclass(frozen=True)
class TimedOut:
    """A run not ready within its start timeout, *timeout* seconds."""

    timeout: float


# A run's readiness: None once the service is ready, else TimedOut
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

    def spawned(self, msg: Spawned) -> None:
        """Take *msg*'s task under its name, held until what it depends on is
        ready; or refuse it: the name is held, or it closes a cycle."""
        if self._scope.task(msg.task_id) is None:
            return  # it has ended: cancelled while pending, say
        if self._holder(msg.name) is not None:
            self._refuse(msg, DuplicateServiceError(msg.name), "duplicate service name")
            return
        cycle = self._cycle(msg.name, msg.depends_on)
        if cycle is not None:
            error = DependencyCycleError(cycle)
            self._refuse(msg, error, "service dependency cycle")
            return
        self._names[msg.name] = msg.task_id
        self._runs[msg.task_id] = _Run(msg.name, msg.depends_on, msg.ready, msg.go)
        for name in msg.depends_on:
            self._waiting.setdefault(name, set()).add(msg.task_id)
        self._release(msg.task_id)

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
        """The task of *done* has ended: its name is free."""
        if done.overdue is not None:
            return  # a lost task's second end: the first one counted
        run = self._runs.pop(done.task_id, None)
        if run is None:
            return
        if self._names.get(run.name) == done.task_id:
            del self._names[run.name]
        if run.go is not None:
            self._unhold(done.task_id, run)

    def expire(self, now: float) -> float | None:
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
            holder = self._holder(dep)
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
    reverse dependency order within the stop timeout, and kill what is left.
    A task whose spawn is not taken by then, pending, is stopped as the
    scope closes."""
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
        book.spawned(msg)
    elif isinstance(msg, Started):
        book.started(msg, now)
    else:
        book.ready(msg)


def _stop_all(
    book: Book, ends: Chan[TaskDone], scope: Scope[Any], timeout: float
) -> None:
    """Stop the services in order, then the scope, within *timeout* seconds;
    then kill each task still running."""
    deadline = time.monotonic() + timeout
    _stop_in_order(book, ends, scope, deadline)
    if not scope.close(max(0.0, deadline - time.monotonic())):
        for task in scope.tasks:
            task.kill()


def _stop_in_order(
    book: Book, ends: Chan[TaskDone], scope: Scope[Any], deadline: float
) -> None:
    """Cancel each run taken once every run depending on it has ended, until
    all have or *deadline* passes. A pending one ends at once."""
    order = book.stop_order()
    stopping: set[int] = set()  # cancelled, their end yet to come
    while order.is_active():
        if _cancel_ready(order, scope, stopping):
            continue  # one had ended: what it used may be next
        left = deadline - time.monotonic()
        if left <= 0:
            return
        try:
            done = ends.recv(timeout=left)
        except TimeoutError:
            return
        book.ended(done)
        if done.task_id in stopping:
            stopping.discard(done.task_id)
            order.done(done.task_id)


def _cancel_ready(
    order: graphlib.TopologicalSorter[int], scope: Scope[Any], stopping: set[int]
) -> bool:
    """Cancel each run *order* has ready to stop, and add it to *stopping*;
    True if one of them had ended already, and is done in *order*."""
    freed = False
    for task_id in order.get_ready():
        task = scope.task(task_id)
        if task is None:  # ended: its end, if still to come, is not waited for
            order.done(task_id)
            freed = True
        else:
            stopping.add(task_id)
            task.cancel()
    return freed
