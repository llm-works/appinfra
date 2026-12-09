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
    # Started for one spawn(target=Target.ISOLATED) job, which alone runs on it
    dedicated: bool
    # Ending by a stop, not retiring: its stop is set, and its tasks are
    # stopping. As the call starts: a stop can still come during it. False in
    # on_worker_setup()
    stopping: bool


class Hooks:
    """Calls a Scheduler makes in every worker process; each does nothing
    unless overridden, by a plain function, not ``async def``.

    A Hooks is pickled to each worker and called there, in the worker's main
    task: a task ``this_task().spawn()`` starts in a call is the worker's
    own and stops with it, unless spawned GLOBAL or ISOLATED, which the main
    runtime spawns. A context variable on_worker_setup() sets is seen by
    every job the worker runs.
    """

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        """Called as the worker starts, before it takes a job; raising fails
        the worker's start, and no job runs on it. The worker takes no job
        until it returns, and the scheduler starts none in its place.

        Shared workers failing in a row stop the scheduler, as any that never
        becomes ready do: what may come up later is retried in the setup.
        """

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        """Called after the worker's last job has ended, before it exits; an
        error is logged. Not called in a worker that was killed or failed,
        or one whose setup failed.

        On a stop (``worker.stopping``) it runs with the worker's stop set: a
        wait in it given that stop raises StoppedError at once, and the tasks
        the setup spawned are already stopping. ``stopping`` is as the call starts: a
        stop can still come during it.
        """


# What a Scheduler calls when given none: nothing
DEFAULT_HOOKS = Hooks()
