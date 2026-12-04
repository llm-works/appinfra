# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The task the calling code runs in, as a context variable: set by task.py,
read by chan."""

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
