# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager of a Services: the one owner of its services' state.

A service's task joins the manager before its setup(): admitted under its
name, or refused. Readiness is the manager's to know; a ready() of a service,
and a wait for it, are requests to the manager. A TaskDone ends a run.
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass, field
from typing import Any

from ..log import Logger
from ..runtime import (
    Chan,
    ChanClosedError,
    ChanRecv,
    ChanReply,
    Scope,
    StoppedError,
    StopSignal,
    TaskDone,
    select,
)
from .errors import DuplicateServiceError, StartTimeoutError


@dataclass(frozen=True)
class Join:
    """A service's task, *task_id*, asks to run under *name*, before setup()."""

    task_id: int
    name: str
    reply: ChanReply[None]


@dataclass(frozen=True)
class Ready:
    """The service of the task *task_id* is ready."""

    task_id: int


@dataclass(frozen=True)
class WaitReady:
    """Answer True once the service of *task_id* is ready; False once its run
    has ended before, for its handle to tell why."""

    task_id: int
    reply: ChanReply[bool]


Request = Join | Ready | WaitReady


@dataclass
class _Run:
    """A service's run, admitted under *name*."""

    name: str
    ready: bool = False
    failed: bool = False  # past its deadline: it is being stopped
    waiters: list[ChanReply[bool]] = field(default_factory=list)


class Book:
    """The state of a Services' runs, read and written by its manager alone."""

    def __init__(self, lg: Logger, scope: Scope[Any], start_timeout: float) -> None:
        self._lg = lg
        self._scope = scope
        self._start_timeout = start_timeout
        self._runs: dict[int, _Run] = {}  # by task id, once joined
        self._names: dict[str, int] = {}  # the task id holding each name
        self._due: list[tuple[float, int]] = []  # a heap: (deadline, task id)
        self._parked: dict[int, list[ChanReply[bool]]] = {}  # waits before a join

    def join(self, msg: Join, now: float) -> None:
        """Admit *msg*'s run under its name, or refuse it: the name is held."""
        holder = self._names.get(msg.name)
        if holder is not None and self._scope.task(holder) is not None:
            self._lg.warning("duplicate service name", extra={"service": msg.name})
            msg.reply.fail(DuplicateServiceError(msg.name))
            return  # its parked waits are answered as its task ends
        self._names[msg.name] = msg.task_id
        waiters = self._parked.pop(msg.task_id, [])
        self._runs[msg.task_id] = _Run(msg.name, waiters=waiters)
        heapq.heappush(self._due, (now + self._start_timeout, msg.task_id))
        msg.reply.answer(None)

    def ready(self, msg: Ready) -> None:
        """The run of *msg* is ready; a second Ready, or one after the run was
        expired, does nothing."""
        run = self._runs.get(msg.task_id)
        if run is not None and not run.ready and not run.failed:
            run.ready = True
            _answer(run.waiters, True)

    def wait_ready(self, msg: WaitReady) -> None:
        """Answer *msg* now if its run is ready or over; else once it is."""
        run = self._runs.get(msg.task_id)
        if run is not None:
            if run.failed:
                msg.reply.fail(self._timed_out(run))
            elif run.ready:
                msg.reply.answer(True)
            else:
                run.waiters.append(msg.reply)
        elif self._scope.task(msg.task_id) is not None:
            self._parked.setdefault(msg.task_id, []).append(msg.reply)
        else:
            msg.reply.answer(False)

    def ended(self, done: TaskDone) -> None:
        """The task of *done* has ended: its name is free, its waits answered."""
        if done.overdue is not None:
            return  # a lost task's second end: the first one counted
        _answer(self._parked.pop(done.task_id, []), False)
        run = self._runs.pop(done.task_id, None)
        if run is None:
            return
        if self._names.get(run.name) == done.task_id:
            del self._names[run.name]
        _answer(run.waiters, False)

    def expire(self, now: float) -> float | None:
        """Stop each run not ready by its deadline; the next deadline, if any."""
        while self._due:
            due, task_id = self._due[0]
            run = self._runs.get(task_id)
            if run is None or run.ready:
                heapq.heappop(self._due)  # over, or ready in time
            elif due > now:
                return due
            else:
                heapq.heappop(self._due)
                self._expire(task_id, run)
        return None

    def _expire(self, task_id: int, run: _Run) -> None:
        """Stop *run*, of *task_id*: it was not ready in time."""
        self._lg.warning("service not ready in time", extra={"service": run.name})
        run.failed = True
        for reply in run.waiters:
            reply.fail(self._timed_out(run))
        run.waiters.clear()
        task = self._scope.task(task_id)
        if task is not None:
            task.cancel()

    def _timed_out(self, run: _Run) -> StartTimeoutError:
        """A new error for each wait: one raised by many would gather their frames."""
        return StartTimeoutError(run.name, self._start_timeout)

    def close(self) -> None:
        """The manager ends: every wait still open is answered as ended; each
        caller waits for its task, which the Services' stop ends."""
        for run in self._runs.values():
            _answer(run.waiters, False)
        for waiters in self._parked.values():
            _answer(waiters, False)
        self._parked.clear()


def _answer(waiters: list[ChanReply[bool]], ready: bool) -> None:
    """Answer each of *waiters* with *ready*, and forget them."""
    for reply in waiters:
        reply.answer(ready)
    waiters.clear()


def manage(
    lg: Logger,
    requests: Chan[Request],
    ends: Chan[TaskDone],
    scope: Scope[Any],
    start_timeout: float,
    stop: StopSignal,
) -> None:
    """Serve *requests* and *ends* until *stop*, then stop the services: the
    scope's close waits up to its timeout, then kills what is left."""
    book = Book(lg, scope, start_timeout)
    with scope:
        try:
            _serve(book, requests, ends, stop)
        finally:
            requests.close()
            _drain(book, requests)
            book.close()


def _serve(
    book: Book, requests: Chan[Request], ends: Chan[TaskDone], stop: StopSignal
) -> None:
    """Take requests and ends, and stop runs past their deadline, until *stop*."""
    cases = (ChanRecv(requests), ChanRecv(ends))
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
        _take(book, value, requests, time.monotonic())


def _take(
    book: Book, value: Request | TaskDone, requests: Chan[Request], now: float
) -> None:
    """Take *value*, a request or an end, into *book*. Before an end, the
    requests buffered by then: its task's Join is among them, as the task sent
    it before it ended."""
    if isinstance(value, TaskDone):
        while True:
            try:
                _take(book, requests.recv(timeout=0), requests, now)
            except TimeoutError:
                break
        book.ended(value)
    elif isinstance(value, Join):
        book.join(value, now)
    elif isinstance(value, Ready):
        book.ready(value)
    else:
        book.wait_ready(value)


def _drain(book: Book, requests: Chan[Request]) -> None:
    """Answer the requests *requests*, closed, still holds: a join is refused,
    the Services stopping; a wait is answered as for an ended run."""
    while True:
        try:
            value = requests.recv(timeout=0)
        except ChanClosedError:
            return
        if isinstance(value, Join):
            value.reply.fail(StoppedError("services stopped"))
        elif isinstance(value, WaitReady):
            value.reply.answer(False)
