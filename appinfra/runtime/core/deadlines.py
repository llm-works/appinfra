# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The kill deadlines of a runtime's cancelled tasks, served by one timer."""

from __future__ import annotations

import heapq
import math

# Most entries one timer takes, under the runtime's lock: more due re-arm it
# at once, so that spawns and ends go on in between
BATCH = 1024

# A deadline and the id of the task it is for
Entry = tuple[float, int]


class Deadlines:
    """A heap of (deadline, task id), with the deadline its one timer is armed
    for; guarded by the runtime's lock. An entry keeps no task alive, and
    stays until its deadline, its task ended or not."""

    def __init__(self) -> None:
        self._heap: list[Entry] = []
        self._armed = math.inf  # no timer

    def add(self, entry: Entry) -> bool:
        """Keep *entry*, made by the caller: this allocates no object; True if
        a timer is to be armed for its deadline, earlier than the one armed."""
        heapq.heappush(self._heap, entry)
        if entry[0] < self._armed:
            self._armed = entry[0]
            return True
        return False

    def due(self, now: float) -> tuple[list[Entry], float | None]:
        """A timer has fired: up to BATCH entries due by *now*, taken off, and
        the deadline to arm the next timer for, *now* or before if more are
        due; None if one is armed for it, or nothing is left."""
        if self._armed <= now:  # the timer armed has fired: this one, or before
            self._armed = math.inf
        due: list[Entry] = []
        while self._heap and self._heap[0][0] <= now and len(due) < BATCH:
            due.append(heapq.heappop(self._heap))
        if self._heap and self._heap[0][0] < self._armed:
            self._armed = self._heap[0][0]
            return due, self._armed
        return due, None
