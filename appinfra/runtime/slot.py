# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The slot a job holds in its Scheduler worker, given back while the job waits
for a task it spawned: the task may need it to run."""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager


class Slot:
    """A job's slot: free while the job is in a wait and a task it spawned
    through the main runtime has not ended. Entered for each wait, which the
    job's tasks in the worker make too."""

    def __init__(self, tell: Callable[[bool], None]) -> None:
        """*tell* is called with True as the slot is given back, False as it is
        taken again. It must not wait: it may be called on rt-io."""
        self._tell = tell
        self._lock = threading.Lock()  # guards everything below
        self._waits = 0
        self._spawned = 0
        self._free = False

    def __enter__(self) -> None:
        """A wait begins."""
        self._count(waits=1)

    def __exit__(self, *exc_info: object) -> None:
        """A wait has ended."""
        self._count(waits=-1)

    def spawned(self) -> None:
        """The job spawned a task."""
        self._count(spawned=1)

    def ended(self) -> None:
        """A task the job spawned has ended."""
        self._count(spawned=-1)

    def _count(self, waits: int = 0, spawned: int = 0) -> None:
        with self._lock:
            self._waits += waits
            self._spawned += spawned
            free = self._waits > 0 and self._spawned > 0
            if free is not self._free:
                self._free = free
                self._tell(free)  # under the lock: told in order


# Set in the context a job's task is spawned in, so in the task's and in those
# of the tasks it spawns in its worker
_slot: contextvars.ContextVar[Slot | None] = contextvars.ContextVar(
    "appinfra_runtime_slot", default=None
)

_NO_SLOT = contextlib.nullcontext()


def _current_slot() -> Slot | None:
    """The slot of the job the caller runs in; None outside a job."""
    return _slot.get()


def _waiting() -> AbstractContextManager[None]:
    """What a wait is made in: the caller's slot, if it holds one."""
    return _slot.get() or _NO_SLOT


@contextlib.contextmanager
def _holding(slot: Slot) -> Iterator[None]:
    """A task spawned in the block holds *slot*."""
    token = _slot.set(slot)
    try:
        yield
    finally:
        _slot.reset(token)
