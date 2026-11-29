# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The task the code runs in, as its context holds it. Apart from task.py,
which sets it: chan reads its token to end a wait when the task is stopped,
and task.py imports chan, for the Chan a task's end is sent on. One variable
for both, typed here by what chan reads: each task's context holds one entry
of the runtime's."""

from __future__ import annotations

import contextvars
from typing import Protocol

from .stop import StopToken


class _HasToken(Protocol):
    @property
    def token(self) -> StopToken: ...


class _Running(Protocol):
    """task._Running, as read here."""

    @property
    def context(self) -> _HasToken: ...


# Set in the task's own context (task._Task.__init__)
_current: contextvars.ContextVar[_Running] = contextvars.ContextVar(
    "appinfra_runtime_task"
)


def _current_token() -> StopToken | None:
    """The token of the task the caller runs in, or None outside a task."""
    running = _current.get(None)
    return None if running is None else running.context.token
