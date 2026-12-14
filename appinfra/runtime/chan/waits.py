# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What watches the waits made in a context: it is told as each begins and
ends; what it does with that is its own."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Protocol


class Watcher(Protocol):
    """Told of waits, from any thread, the I/O thread included: it must
    neither wait nor raise."""

    def wait_began(self) -> None:
        """A wait begins."""
        ...

    def wait_ended(self) -> None:
        """A wait has ended."""
        ...


# Set in a context, and so in those copied from it
_watcher: contextvars.ContextVar[Watcher | None] = contextvars.ContextVar(
    "appinfra_runtime_watcher", default=None
)

_UNWATCHED = contextlib.nullcontext()


def current_watcher() -> Watcher | None:
    """What watches the caller's waits; None if nothing does."""
    return _watcher.get()


def waiting() -> AbstractContextManager[None]:
    """What a wait is made in: the caller's watcher, if any, is told of it."""
    watcher = _watcher.get()
    return _UNWATCHED if watcher is None else wait_of(watcher)


@contextlib.contextmanager
def wait_of(watcher: Watcher) -> Iterator[None]:
    """*watcher* is told that a wait begins, and that it has ended."""
    watcher.wait_began()
    try:
        yield
    finally:
        watcher.wait_ended()


@contextlib.contextmanager
def watched_by(watcher: Watcher | None) -> Iterator[None]:
    """What waits in the block, or in a context copied in it, is watched by
    *watcher*; by nothing if None."""
    token = _watcher.set(watcher)
    try:
        yield
    finally:
        _watcher.reset(token)
