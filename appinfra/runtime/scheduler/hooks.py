# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Scheduler calls in each of its worker processes: subclass Hooks to
run something of an application's own there."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WorkerInfo:
    """The worker process a hook is called in."""

    id: int
    dedicated: bool  # started for one spawn(process=True) job, which alone runs on it


class Hooks:
    """Calls a Scheduler makes in every worker process; each does nothing
    unless overridden.

    A Hooks is pickled to each worker and called there, in the worker's main
    task: a task ``this_task().spawn()`` starts in a call is the worker's
    own and stops with it, and a context variable on_worker_setup() sets is
    seen by every job the worker runs.
    """

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        """Called as the worker starts, before it takes a job; raising fails
        the worker's start, and no job runs on it."""

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        """Called after the worker's last job has ended, before it exits; an
        error is logged. Not called in a worker that was killed, or one
        whose setup failed."""


# What a Scheduler calls when given none: nothing
DEFAULT_HOOKS = Hooks()
