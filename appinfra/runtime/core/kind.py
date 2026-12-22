# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a task runs as, for the task and for the policy of its cancel."""

from __future__ import annotations

import enum


class TaskKind(enum.Enum):
    """What a task runs as: a coroutine on the runtime's loop, a call on a
    thread of its own, or a call in a child process."""

    LOOP = "loop"
    THREAD = "thread"
    PROCESS = "process"
