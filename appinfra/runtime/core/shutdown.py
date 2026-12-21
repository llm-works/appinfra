# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a runtime's join(): its wait for each task, and its stages."""

from __future__ import annotations

import time
from collections.abc import Callable

from .task import _Task

# Waits up to so many seconds for a task's end; False if it has not ended
Ended = Callable[[_Task, float], bool]

# Seconds each of the runtime's own stages has to end after the tasks: the
# ends still on their way, the loop, rt-io, then the relay
STAGE_TIMEOUT = 0.25


def _joined(t: _Task, deadline: float, ended: Ended) -> bool:
    """Wait until *deadline* for *t*'s end, and then its call's, unless it was
    lost; False if it has not ended."""
    if not ended(t, _left(deadline)):
        return False
    if not t.lost:
        t.join(_left(deadline))
    return True


def _left(deadline: float) -> float:
    """Seconds to *deadline*; 0 once it has passed."""
    return max(0.0, deadline - time.monotonic())
