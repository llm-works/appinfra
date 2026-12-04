# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The task ids of a process task's child, from ranges the root reserves."""

from __future__ import annotations

import contextlib
import threading

from ..chan.crossing import Asked, ask_soon
from ..chan.errors import ClosedError


class TaskIds:
    """In a process task's child: the ids of the tasks it spawns, taken from
    ranges of *size* the root runtime reserves, so ids are unique across the
    process tree."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._lock = threading.Lock()  # guards everything below
        self._next = 0  # the next id of the range in use
        self._end = 0  # past the range's last id: none in use yet
        self._coming: Asked | None = None  # the next range, asked for

    def take(self) -> int:
        """The next id; waits for a range if none is left.

        Raises:
            ClosedError: If the link to the parent has ended.
            RuntimeError: With the error the parent answered the request with.
        """
        with self._lock:
            if self._next == self._end:
                coming, self._coming = self._coming or self._ask(), None
                self._next = coming.wait()
                self._end = self._next + self._size
            task_id = self._next
            self._next += 1
            if self._coming is None and self._end - self._next <= self._size // 2:
                # The link gone, this id still serves: the take that finds
                # the range used up raises
                with contextlib.suppress(ClosedError):
                    self._coming = self._ask()
            return task_id

    def _ask(self) -> Asked:
        """Ask the root for a range; its answer is the range's first id."""
        return ask_soon("task_id", self._size)
