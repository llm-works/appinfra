# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's end as its waiters get it: the outcome wait() returns or raises,
and the TaskDone sent on its done channel."""

from __future__ import annotations

import contextlib
from typing import Any

from ..chan import Chan, ClosedError
from ..chan.chan import _copied
from ..errors import StoppedError
from .task import TaskDone, _Task


def _noop() -> None:
    """What unregisters a function a task's end has called already."""


def _outcome(t: _Task) -> Any:
    """What *t*, ended, returned; or raise its error."""
    if t.exception is not None:
        raise t.exception.with_traceback(t.exception_tb)
    error = _error(t)
    if error is not None:
        raise error
    return t.result


def _error(t: _Task) -> BaseException | None:
    """*t*'s end as an error: what it raised, StoppedError if stopped, else None."""
    if t.exception is not None:
        return t.exception
    if t.stopped:
        return StoppedError(f"task {t.id} was stopped")
    return None


def _snapshot(end: TaskDone) -> TaskDone:
    """A pickled and unpickled copy of *end*; if it cannot be copied, a TaskDone
    whose error is a RuntimeError naming why."""
    try:
        copy: TaskDone = _copied(end)
    except Exception as e:
        error = RuntimeError(f"task {end.task_id} ended unpicklable: {e!r}")
        return TaskDone(end.task_id, end.name, None, error)
    return copy


async def _asend(chan: Chan[Any], value: Any) -> None:
    """Send *value* once *chan* has room; dropped if it is closed meanwhile."""
    with contextlib.suppress(ClosedError):
        await chan.asend(value)
