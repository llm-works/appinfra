# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager's deadlines, soonest first."""

from __future__ import annotations

import heapq
import itertools
import time
from collections.abc import Callable


class Timers:
    """Calls due at a deadline; read and fired by the manager's loop alone."""

    def __init__(self) -> None:
        self._heap: list[tuple[float, int, Callable[[], None]]] = []
        self._seq = itertools.count()

    def after(self, delay: float, fn: Callable[[], None]) -> None:
        """Call *fn* once *delay* seconds have passed; *fn* checks whether it still applies."""
        heapq.heappush(self._heap, (time.monotonic() + delay, next(self._seq), fn))

    def wait(self) -> float | None:
        """Seconds until the next deadline; None without one."""
        if not self._heap:
            return None
        return max(0.0, self._heap[0][0] - time.monotonic())

    def fire(self) -> None:
        """Call every *fn* whose deadline has passed."""
        now = time.monotonic()
        while self._heap and self._heap[0][0] <= now:
            heapq.heappop(self._heap)[2]()
