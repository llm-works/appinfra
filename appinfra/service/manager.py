# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager of a Services: the one owner of its services' names and start
deadlines.

A service's task joins the manager before its setup(): admitted under its
name, or refused. Its readiness is a Promise the service settles; past the
start deadline the manager settles it instead, and stops the service. A
TaskDone ends a run.
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass
from typing import Any

from ..log import Logger
from ..runtime import (
    Chan,
    ChanClosedError,
    ChanRecv,
    ChanReply,
    Promise,
    Scope,
    StoppedError,
    StopSignal,
    TaskDone,
    select,
)
from .errors import DuplicateServiceError


@dataclass(frozen=True)
class TimedOut:
    """A run not ready within its start timeout, *timeout* seconds."""

    timeout: float


# A run's readiness: None once the service is ready, else TimedOut
Readiness = Promise[TimedOut | None]


@dataclass(frozen=True)
class Join:
    """A service's task, *task_id*, asks to run under *name*, before setup();
    *ready* is its readiness."""

    task_id: int
    name: str
    ready: Readiness
    reply: ChanReply[None]


class Book:
    """The state of a Services' runs, read and written by its manager alone."""

    def __init__(self, lg: Logger, scope: Scope[Any], start_timeout: float) -> None:
        self._lg = lg
        self._scope = scope
        self._start_timeout = start_timeout
        self._runs: dict[int, str] = {}  # each joined run's name, by task id
        self._names: dict[str, int] = {}  # the task id holding each name
        # A heap of (deadline, task id, readiness): the task id is unique, so
        # a readiness is never compared
        self._due: list[tuple[float, int, Readiness]] = []

    def join(self, msg: Join, now: float) -> None:
        """Admit *msg*'s run under its name, or refuse it: the name is held."""
        holder = self._names.get(msg.name)
        if holder is not None and self._scope.task(holder) is not None:
            self._lg.warning("duplicate service name", extra={"service": msg.name})
            msg.reply.fail(DuplicateServiceError(msg.name))
            return
        self._names[msg.name] = msg.task_id
        self._runs[msg.task_id] = msg.name
        heapq.heappush(self._due, (now + self._start_timeout, msg.task_id, msg.ready))
        msg.reply.answer(None)

    def ended(self, done: TaskDone) -> None:
        """The task of *done* has ended: its name is free."""
        if done.overdue is not None:
            return  # a lost task's second end: the first one counted
        name = self._runs.pop(done.task_id, None)
        if name is not None and self._names.get(name) == done.task_id:
            del self._names[name]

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
            "service not ready in time", extra={"service": self._runs[task_id]}
        )
        task.cancel()


def manage(
    lg: Logger,
    joins: Chan[Join],
    ends: Chan[TaskDone],
    scope: Scope[Any],
    start_timeout: float,
    stop: StopSignal,
) -> None:
    """Serve *joins* and *ends* until *stop*, then stop the services: the
    scope's close waits up to its timeout, then kills what is left."""
    book = Book(lg, scope, start_timeout)
    with scope:
        try:
            _serve(book, joins, ends, stop)
        finally:
            joins.close()
            _drain(joins)


def _serve(
    book: Book, joins: Chan[Join], ends: Chan[TaskDone], stop: StopSignal
) -> None:
    """Take joins and ends, and stop runs past their deadline, until *stop*."""
    cases = (ChanRecv(joins), ChanRecv(ends))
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
        _take(book, value, joins, time.monotonic())


def _take(book: Book, value: Join | TaskDone, joins: Chan[Join], now: float) -> None:
    """Take *value*, a join or an end, into *book*. Before an end, the joins
    buffered by then: its task's is among them, as the task sent it before it
    ended."""
    if isinstance(value, TaskDone):
        while True:
            try:
                book.join(joins.recv(timeout=0), now)
            except TimeoutError:
                break
        book.ended(value)
    else:
        book.join(value, now)


def _drain(joins: Chan[Join]) -> None:
    """Refuse the Joins *joins*, closed, still holds: the Services is stopping."""
    while True:
        try:
            join = joins.recv(timeout=0)
        except ChanClosedError:
            return
        join.reply.fail(StoppedError("services stopped"))
