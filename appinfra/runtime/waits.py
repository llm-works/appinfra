# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What watches the waits of a task, and the tasks it has the main runtime
spawn. The runtime tells it of each; what it does with that is its own."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Protocol


class Watcher(Protocol):
    """Told of waits and spawns, from any thread, rt-io included: it must
    neither wait nor raise."""

    # True if the task is in a Scope of the main process
    scoped: bool

    def wait_began(self) -> None:
        """A wait begins."""
        ...

    def wait_ended(self) -> None:
        """A wait has ended."""
        ...

    def task_spawned(self) -> None:
        """A task was spawned by the main runtime."""
        ...

    def task_ended(self) -> None:
        """Such a task has ended."""
        ...


# Set in the context a task is spawned in, so in the task's and in those of
# the tasks it spawns in its process
_watcher: contextvars.ContextVar[Watcher | None] = contextvars.ContextVar(
    "appinfra_runtime_watcher", default=None
)

_UNWATCHED = contextlib.nullcontext()


def _current_watcher() -> Watcher | None:
    """What watches the caller's task; None if nothing does."""
    return _watcher.get()


def _waiting() -> AbstractContextManager[None]:
    """What a wait is made in: the caller's watcher, if any, is told of it."""
    watcher = _watcher.get()
    return _UNWATCHED if watcher is None else _wait_of(watcher)


@contextlib.contextmanager
def _wait_of(watcher: Watcher) -> Iterator[None]:
    """*watcher* is told that a wait begins, and that it has ended."""
    watcher.wait_began()
    try:
        yield
    finally:
        watcher.wait_ended()


@contextlib.contextmanager
def _watched_by(watcher: Watcher | None) -> Iterator[None]:
    """A task spawned in the block is watched by *watcher*, by nothing if None."""
    token = _watcher.set(watcher)
    try:
        yield
    finally:
        _watcher.reset(token)
