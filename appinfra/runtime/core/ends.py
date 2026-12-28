# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's end as its waiters get it: the outcome wait() returns or raises,
and the TaskDone sent on its done channel."""

from __future__ import annotations

import contextlib
import dataclasses
import time
import traceback
from typing import Any

from ...log import Logger
from ..chan import Chan, ClosedError
from ..chan.chan import copied
from ..chan.link import describe
from ..errors import StoppedError, TaskLostError
from .cancel.refusal import with_cancel
from .task import TaskDone, _Task


def _noop() -> None:
    """What unregisters a function a task's end has called already."""


def trace_of(error: BaseException) -> str:
    """*error*'s traceback, formatted: what a pickled copy of it has not."""
    return "".join(traceback.format_exception(error))


def bounded(text: str, limit: int) -> str:
    """*text*, cut to *limit* characters if longer, saying how many went."""
    limit = max(limit, 0)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[... {len(text) - limit} more characters]"


def in_process_of(task_id: int) -> str:
    """Where task *task_id*'s error was raised, for note_trace()."""
    return f"the process of task {task_id}"


def add_trace(
    error: BaseException, where: str, trace: str
) -> tuple[str, Exception | None]:
    """Add *trace*, of *error* as raised in *where*, to *error* as a note: it
    crosses to another process without its traceback. The note, and what
    add_note() raised if *error* took none: its __notes__ no list, or refused."""
    note = f"Traceback in {where}:\n{trace}"
    try:
        error.add_note(note)
    except Exception as e:
        return note, e
    return note, None


def note_trace(
    lg: Logger, error: BaseException, task_id: int, where: str, trace: str
) -> str:
    """add_trace(), for task *task_id*, logged if *error* takes no note; the
    note either way."""
    note, refused = add_trace(error, where, trace)
    if refused is not None:
        log_unnoted(lg, refused, task_id, where, note)
    return note


def log_unnoted(
    lg: Logger, refused: Exception, task_id: int, where: str, note: str
) -> None:
    """Log that task *task_id*'s error took no traceback note, as *refused*,
    with the *note* it did not take."""
    lg.warning(
        "task traceback cannot be attached to its error",
        extra={
            "task_id": task_id,
            "where": where,
            "exception": refused,
            "traceback": note,
        },
    )


def not_sent(why: str) -> RuntimeError:
    """The error a task's end is told as when its own could not be sent: *why*."""
    return RuntimeError(f"how the task ended could not be sent: {why}")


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
    result = None if t.lost else t.result
    return TaskDone(t.id, t.name, result, _error(t), cancelled=t.ended_cancelled)


def _late(t: _Task) -> TaskDone:
    """How the call of *t*, lost before, ended after all: for its done channel."""
    overdue = time.monotonic() - t.lost_at
    return TaskDone(t.id, t.name, t.result, _call_error(t), overdue, t.ended_cancelled)


def _error(t: _Task) -> BaseException | None:
    """*t*'s end as an error: TaskLostError if it was lost, whatever its call
    did since; else as its call ended."""
    return TaskLostError(t.id) if t.lost else _call_error(t)


def _call_error(t: _Task) -> BaseException | None:
    """What *t*'s call raised, StoppedError if its stop ended it, else None."""
    if t.exception is not None:
        return t.exception
    if t.stopped:
        # With what ended it: one that waits for it may be about to stop too
        return with_cancel(StoppedError(f"task {t.id} was stopped"), t.refused_for)
    return None


def _snapshot(end: TaskDone) -> TaskDone:
    """A pickled and unpickled copy of *end*; if it cannot be copied, a TaskDone
    whose error is a RuntimeError naming why."""
    try:
        copy: TaskDone = copied(end)
    except Exception as e:
        return dataclasses.replace(end, result=None, error=not_sent(describe(e)))
    return copy


async def _asend(chan: Chan[Any], value: Any) -> None:
    """Send *value* once *chan* has room; dropped if it is closed meanwhile."""
    with contextlib.suppress(ClosedError):
        await chan.asend(value)
