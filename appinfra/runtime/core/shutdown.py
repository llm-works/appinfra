# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a stop: which tasks outlived it, and the force that ends the
killable ones, SIGTERM then SIGKILL, a grace apart."""

from __future__ import annotations

import functools
import operator
import time

from ..io import IO
from .loop import _LoopTask
from .task import _in_task, _Task

# Seconds stop() waits for rt-io at least, once its budget is spent: an idle
# rt-io ends well within it, so it is joined; a busy one (a payload slow to
# encode or decode) adds at most this past the budget
IO_STOP_FLOOR = 0.1


def _still_running(tasks: list[_Task], deadline: float, grace: float) -> list[_Task]:
    """The *tasks* still running once the loop has stopped and the killable
    ones have been ended by force (_escalate())."""
    late = _overdue(tasks, deadline)
    killable = _escalate([t for t in late if t.killable], grace)
    return [t for t in late if not t.killable] + killable


def _unjoined(tasks: list[_Task], deadline: float) -> list[_Task]:
    """The *tasks* still running at *deadline*, each waited for until then,
    on a running loop as well. A task flushing the runtime does not wait for
    itself."""
    return [
        t
        for t in tasks
        if not _in_task(t) and not t.join(max(0.0, deadline - time.monotonic()))
    ]


def _overdue(tasks: list[_Task], deadline: float) -> list[_Task]:
    """The *tasks* still running at *deadline*. A thread or process task is
    waited for until then; a loop task only checked, as the loop's stop had
    its time already. A task stopping the runtime does not wait for
    itself."""
    late = []
    for t in tasks:
        if _in_task(t):
            continue
        if isinstance(t, _LoopTask):
            ended = not t.is_running()
        else:
            ended = t.join(max(0.0, deadline - time.monotonic()))
        if not ended:
            late.append(t)
    return late


def _escalate(late: list[_Task], grace: float) -> list[_Task]:
    """Terminate every one of *late*, killable tasks, then wait for them, all
    against one deadline *grace* seconds away; kill the survivors and wait for
    them the same way. No task's wait delays another's signal.

    Returns:
        The tasks still running after the kill's grace.
    """
    for end in (operator.methodcaller("terminate"), operator.methodcaller("kill")):
        if not late:
            break
        for t in late:
            end(t)
        deadline = time.monotonic() + grace
        late = [t for t in late if not t.join(max(0.0, deadline - time.monotonic()))]
    return late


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
