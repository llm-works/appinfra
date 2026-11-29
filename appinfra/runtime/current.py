# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The token of the task the code runs in. Apart from task.py, which sets it:
chan reads it to end a wait when the task is stopped, and task.py imports
chan, for the Chan a task's end is sent on."""

from __future__ import annotations

import contextvars

from .stop import StopToken

# Set in the task's own context, with the rest of who it is (_Task.__init__)
_token: contextvars.ContextVar[StopToken] = contextvars.ContextVar(
    "appinfra_runtime_task_token"
)


def _current_token() -> StopToken | None:
    """The token of the task the caller runs in, or None outside a task."""
    return _token.get(None)
