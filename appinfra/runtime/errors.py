# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Errors of the runtime."""


class StoppedError(Exception):
    """A wait ended because the token of the task it runs in was stopped: a
    channel's send or receive, or Task.wait() or ``await task`` for a task its
    stop ended before it returned. A task that ends with it while its token is stopped is
    stopped, not failed."""


class TaskKilled(BaseException):
    """Raised in a function running on a thread by its task's kill(), where
    the function is: its cleanup code runs, and the task ends as stopped. Not
    an Exception, so ``except Exception`` does not swallow it. A function
    inside a blocking call sees it when that call returns."""


class ProcessExitError(Exception):
    """A task's process exited without reporting how its call ended: killed,
    crashed, or ended by os._exit(). *exitcode* is the process's: negative for
    the signal that ended it."""

    def __init__(self, task_id: int, exitcode: int | None) -> None:
        # Both in args, which pickling passes back to __init__: a done process
        # channel pickles the error again
        super().__init__(task_id, exitcode)
        self.task_id = task_id
        self.exitcode = exitcode

    def __str__(self) -> str:
        """``task 7's process exited with code -9``."""
        return f"task {self.task_id}'s process exited with code {self.exitcode}"
