# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's end as its waiters get it: the outcome wait() returns or raises,
and the TaskDone sent on its done channel."""

from __future__ import annotations

import contextlib
import dataclasses
import time
from typing import Any

from ..chan import Chan, ClosedError
from ..chan.chan import _copied
from ..errors import StoppedError, TaskLostError
from .task import TaskDone, _Task


def _noop() -> None:
    """What unregisters a function a task's end has called already."""


def _outcome(t: _Task) -> Any:
    """What *t*, ended, returned; or raise its error."""
    if t.exception is not None and not t.lost:
        raise t.exception.with_traceback(t.exception_tb)
    error = _error(t)
    if error is not None:
        raise error
    return t.result


def _done(t: _Task) -> TaskDone:
    """*t*'s end as it is reported; a lost task's has no result."""
    return TaskDone(t.id, t.name, None if t.lost else t.result, _error(t))


def _late(t: _Task) -> TaskDone:
    """How the call of *t*, lost before, ended after all: for its done channel."""
    overdue = time.monotonic() - t.lost_at
    return TaskDone(t.id, t.name, t.result, _call_error(t), overdue)


def _error(t: _Task) -> BaseException | None:
    """*t*'s end as an error: TaskLostError if it was lost, whatever its call
    did since; else as its call ended."""
    return TaskLostError(t.id) if t.lost else _call_error(t)


def _call_error(t: _Task) -> BaseException | None:
    """What *t*'s call raised, StoppedError if its stop ended it, else None."""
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
        return dataclasses.replace(end, result=None, error=error)
    return copy


async def _asend(chan: Chan[Any], value: Any) -> None:
    """Send *value* once *chan* has room; dropped if it is closed meanwhile."""
    with contextlib.suppress(ClosedError):
        await chan.asend(value)
