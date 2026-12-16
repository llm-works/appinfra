# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager of a Services, its supervisor: the one owner of its services'
names, their dependencies, start deadlines and restarts.

A service's task is spawned pending, behind a go Promise (runtime After),
and its spawn is told to the manager: it lets the task go under its name
once each service it depends on is ready, or refuses it, which stops it
before it starts. A pending task holds no worker. The run tells the manager
as it starts, and as it is ready; past the start deadline the manager
settles its readiness instead, and stops it. A TaskDone ends a run; the
service's RestartPolicy may spawn the next under its name. The stop takes
the services down in reverse dependency order.
"""

from __future__ import annotations

import time
from typing import Any

from ..log import Logger
from ..runtime import (
    Chan,
    ChanRecv,
    Scope,
    StoppedError,
    StopSignal,
    TaskDone,
    select,
)
from .book import Book, Respawn
from .config import Config
from .messages import Current, Message, Spawned, Started
from .stop import stop_all


def manage(
    lg: Logger,
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    scope: Scope[Any],
    config: Config,
    stop: StopSignal,
    respawn: Respawn,
) -> None:
    """Serve *inbox* and *ends* until *stop*, restarting services through
    *respawn* as their policies say, then stop the services in reverse
    dependency order within the stop timeout, each killed past its share of
    it. A task whose spawn is not taken by then, pending, is stopped as the
    scope closes."""
    book = Book(lg, scope, config.start_timeout, respawn)
    try:
        _serve(book, inbox, ends, stop)
    finally:
        inbox.close()  # a spawn from now on is refused
        book.stop()
        try:
            stop_all(book, ends, scope, config.stop_timeout)
        finally:
            book.closed()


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
    """Take a spawn, a start, a readiness or a lookup into *book*."""
    if isinstance(msg, Spawned):
        book.spawned(msg, now)
    elif isinstance(msg, Started):
        book.started(msg, now)
    elif isinstance(msg, Current):
        book.current(msg)
    else:
        book.ready(msg)
