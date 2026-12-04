# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a stop: which tasks outlived it, and the force that ends a
killable one its own stop's timeout did not, SIGTERM then SIGKILL, a grace
apart."""

from __future__ import annotations

import functools
import time

from ..io import IO
from .task import _in_task, _Task

# Seconds shutdown() waits for rt-io at least, once its budget is spent: an idle
# rt-io ends well within it, so it is joined; a busy one (a payload slow to
# encode or decode) adds at most this past the budget
IO_STOP_FLOOR = 0.1


def _unjoined(tasks: list[_Task], deadline: float) -> list[_Task]:
    """The *tasks* still running at *deadline*, each waited for until then,
    on a running loop as well. A task flushing the runtime does not wait for
    itself."""
    return [
        t
        for t in tasks
        if not _in_task(t) and not t.join(max(0.0, deadline - time.monotonic()))
    ]


def _terminate_late(io: IO, t: _Task, grace: float) -> None:
    """On rt-io: terminate *t*, which outlived its stop's timeout, and kill
    it *grace* seconds later if it outlives that too."""
    if not t.ended:
        t.terminate()
        io.call_at(time.monotonic() + grace, functools.partial(_kill_late, t))


def _kill_late(t: _Task) -> None:
    """On rt-io: kill *t*, which outlived its SIGTERM's grace."""
    if not t.ended:
        t.kill()
