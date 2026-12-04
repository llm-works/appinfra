# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process task's child killed from outside, as a crash ends it."""

import contextlib
import os
import signal

from appinfra.runtime import TaskProcess


def crash(process: TaskProcess) -> None:
    """Send *process* SIGKILL from outside its task, which is told nothing:
    the task ends as failed, not as stopped. Nothing for a child that has
    not started or has ended."""
    detail = process.detail()
    if detail.pid is None or not detail.alive:
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(detail.pid, signal.SIGKILL)
