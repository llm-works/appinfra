# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The slot a job holds in its worker, given back while the job waits for a
task it spawned, or one in a Scope it made: the task may need it to run."""

from __future__ import annotations

import threading
from collections.abc import Callable


class Slot:
    """A job's slot: free while the job is in a wait and a task it spawned
    through the main runtime, or others spawned in a Scope it made, has not
    ended. The TaskWatcher of the job's task, so that of the tasks the job
    spawns in its worker too."""

    def __init__(self, tell: Callable[[bool], None]) -> None:
        """*tell* is called with True as the slot is given back, False as it is
        taken again. It must not wait: it may be called on rt-io."""
        self._tell = tell
        # Guards everything below. Reentrant: a garbage collection as it is held
        # may close a coroutine that waits, on this thread, which ends its wait
        self._lock = threading.RLock()
        self._waits = 0
        self._spawned = 0
        self._free = False
        self._telling = False  # _tell() is running

    def wait_began(self) -> None:
        """A wait of the job begins."""
        self._count(waits=1)

    def wait_ended(self) -> None:
        """A wait of the job has ended."""
        self._count(waits=-1)

    def task_spawned(self) -> None:
        """The job spawned a task, or another did in a Scope the job made."""
        self._count(spawned=1)

    def task_ended(self) -> None:
        """Such a task has ended."""
        self._count(spawned=-1)

    def _count(self, waits: int = 0, spawned: int = 0) -> None:
        with self._lock:
            self._waits += waits
            self._spawned += spawned
            if not self._telling:  # else it is told once _tell() returns
                self._telling = True
                try:
                    self._tell_changes()
                finally:
                    self._telling = False

    def _tell_changes(self) -> None:
        """Tell of each change of the slot, in order; under the lock."""
        while (free := self._waits > 0 and self._spawned > 0) is not self._free:
            self._free = free
            self._tell(free)
