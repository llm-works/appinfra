# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's end as its waiters get it: the outcome wait() returns or raises,
and the TaskDone sent on its done channel."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from ..chan import Chan, ClosedError
from ..chan.chan import _copied
from ..errors import StoppedError
from .task import TaskDone, _Task


def _resolve(future: asyncio.Future[bool], ended: bool) -> None:
    """On its loop: resolve *future*, a wait for a task, with whether the
    task has *ended* or the wait's time is up; unless it is resolved already,
    or a cancel ended it."""
    if not future.done():
        future.set_result(ended)


def _noop() -> None:
    """What unregisters a function a task's end has called already."""


def _outcome(t: _Task) -> Any:
    """What *t*, ended, returned; or raise its error. What its call raised is
    raised from the task's own traceback each time, as asyncio.Future does:
    raised again as is, it would collect every wait's frames."""
    if t.exception is not None:
        raise t.exception.with_traceback(t.exception_tb)
    error = _error(t)
    if error is not None:
        raise error
    return t.result


def _error(t: _Task) -> BaseException | None:
    """How *t* ended, as an error: what its call raised, StoppedError if its
    stop ended it without a result, None if it returned."""
    if t.exception is not None:
        return t.exception
    if t.stopped:
        return StoppedError(f"task {t.id} was stopped")
    return None


def _snapshot(end: TaskDone) -> TaskDone:
    """A copy of *end*, as it crosses to another process: pickled and
    unpickled now, so what is sent later is the result as it was. One that
    cannot be is a TaskDone with a RuntimeError naming why, in place of its
    result and error: the runtime sends it, so there is no caller to raise to,
    and the end would never arrive. Costs a round trip, once per task."""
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
