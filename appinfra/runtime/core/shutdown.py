# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a runtime's join(): its wait for each task, and its stages."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable

from .task import _Task

# Waits up to so many seconds for a task's end, None without a bound; False
# if it has not ended
Ended = Callable[[_Task, float | None], bool]

# Seconds each stage of a runtime's close has after the tasks, besides what
# those before it left: its spawner with its workers, the ends still on their
# way, the loop, rt-io, then the relay. A second in all
STAGE_TIMEOUT = 0.2
# The share of the first one's kept for a worker killed in it to end
KILL_SHARE = 0.25


def _joined(t: _Task, deadline: float, ended: Ended) -> bool:
    """Wait until *deadline* for *t*'s end, and then its call's, unless it was
    lost; False if it has not ended."""
    if not ended(t, _left(deadline)):
        return False
    if not t.lost:
        t.join(_left(deadline))
    return True


def _left(deadline: float) -> float | None:
    """Seconds to *deadline*, 0 once it has passed, at most what a lock takes;
    None for an infinite one, which no wait takes as a timeout."""
    if math.isinf(deadline):
        return None
    return min(threading.TIMEOUT_MAX, max(0.0, deadline - time.monotonic()))
