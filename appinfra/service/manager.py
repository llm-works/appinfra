# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager of a Services, its supervisor: the one owner of its services'
names, dependencies, start deadlines, restarts and stop."""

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
    """Serve *inbox* and *ends* until *stop*, then stop the services."""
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
    """Take *value*, a message or an end, into *book*."""
    if isinstance(value, TaskDone):
        # The messages buffered first: the task's own were sent before it ended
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
