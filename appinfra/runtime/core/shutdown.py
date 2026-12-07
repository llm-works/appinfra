# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a shutdown or flush: which tasks outlived their wait."""

from __future__ import annotations

import time
from collections.abc import Callable

from .task import _in_task, _Task

# Seconds shutdown() waits for rt-io at least, once its budget is spent: an idle
# rt-io ends well within it, so it is joined; a busy one (a payload slow to
# encode or decode) adds at most this past the budget
IO_STOP_FLOOR = 0.1


# Waits up to so many seconds for a task's end; False if it has not ended
Ended = Callable[[_Task, float], bool]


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
