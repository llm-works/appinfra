# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Errors of the runtime.

StoppedError is the channels' (chan/errors.py). Task.wait() and ``await task``
raise it too, for a task its stop ended before it returned; a task that ends
with it once a cancel has reached the task, or with the refusal of a spawn for
a cancel that is to reach it, is stopped, not failed."""

from typing import Any

from .chan.errors import StoppedError as StoppedError


class NotRunningError(RuntimeError):
    """spawn() on a runtime not started yet, shutting down, or shut down."""

    __slots__ = ("_cancelled",)  # as StoppedError's
    _cancelled: Any


class RuntimeFailedError(NotRunningError):
    """A thread of the runtime's own, rt-io or its log thread, ended with an
    exception, its cause: the runtime cancelled its tasks, and spawn() and
    join() raise this."""

    def __init__(self, thread: str) -> None:
        super().__init__(thread)  # in args: pickling passes it back
        self.thread = thread

    def __str__(self) -> str:
        """``runtime failed: appinfra-rt-io ended``."""
        return f"runtime failed: {self.thread} ended"


class ProcessExitError(Exception):
    """A task's process exited without reporting how its call ended.

    *exitcode* is the process's: negative for the signal that ended it."""

    def __init__(self, task_id: int, exitcode: int | None) -> None:
        # Both in args, which pickling passes back to __init__: a done process
        # channel pickles the error again
        super().__init__(task_id, exitcode)
        self.task_id = task_id
        self.exitcode = exitcode

    def __str__(self) -> str:
        """``task 7's process exited with code -9``."""
        return f"task {self.task_id}'s process exited with code {self.exitcode}"


class TaskLostError(Exception):
    """A task was still running after its hard stop, and the runtime let go
    of it: what Task.wait() raises for it, and its TaskDone carries. Its
    function runs on, and the runtime waits for it no more."""

    def __init__(self, task_id: int) -> None:
        super().__init__(task_id)  # in args: pickling passes it back
        self.task_id = task_id

    def __str__(self) -> str:
        """``task 7 was lost: still running after its hard stop``."""
        return f"task {self.task_id} was lost: still running after its hard stop"


class SchedulerFullError(RuntimeError):
    """spawn() on a Scheduler with no room left for the task: every worker
    runs as many as its policy allows. A task ends with it if launched only
    after its spawn() returned, as one held in a Pool, or if the policy's
    place() finds no worker for it."""


class PoolFullError(RuntimeError):
    """spawn() on a Pool with a *capacity*, all its slots taken and as many
    tasks waiting for one. A task ends with it if it comes to a full Pool from
    a gate in front: another Pool, or an After."""


class WorkerNotReadyError(Exception):
    """A Scheduler worker was not ready within its policy's ready_timeout, and
    was killed: what the tasks given to it, or a scheduler that fails of it,
    end with."""
