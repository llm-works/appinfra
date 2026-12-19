# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a shutdown or flush: which tasks outlived their wait."""

from __future__ import annotations

import time
from collections.abc import Callable

from .task import _in_task, _Task

# Waits up to so many seconds for a task's end; False if it has not ended
Ended = Callable[[_Task, float], bool]

# A shutdown's timeout: the tasks' share of it. The ends still on their way
# get the rest, from the tasks' end, however long they took
TASKS_SHARE = 0.9
# Seconds each of the runtime's own stages has to end after them: the loop,
# rt-io, then the relay
STAGE_TIMEOUT = 0.25


def _unjoined(tasks: list[_Task], deadline: float, ended: Ended) -> list[_Task]:
    """The *tasks* not *ended* at *deadline*, each waited for until then."""
    return [t for t in tasks if not _in_task(t) and not _joined(t, deadline, ended)]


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
