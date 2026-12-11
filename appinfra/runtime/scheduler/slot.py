# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The slot a job holds in its worker, given back while the job waits for a
task it spawned: the task may need it to run."""

from __future__ import annotations

import threading
from collections.abc import Callable


class Slot:
    """A job's slot: free while the job is in a wait and a task it spawned
    through the main runtime has not ended. The Watcher of the job's task, so
    that of the tasks the job spawns in its worker too."""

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
