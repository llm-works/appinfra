# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task: the Task its spawn returns, and whether it is ready."""

from __future__ import annotations

from ..runtime import Chan, Promise, Scope, StopSignal, Target, Task, TaskDone
from .base import AsyncService, Service
from .lifecycle import run_async, run_sync


class ServiceTask(Task):
    """The task a service runs as: its stop, state, result and error are the
    task's; it adds whether the service is ready.

    Its name is the service's.
    """

    # Set on the handle as it is spawned
    _readiness: Promise[None]

    def wait_ready(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> None:
        """Wait up to *timeout* seconds for the service to be ready.

        Raises:
            NotReadyError: If its task ended before it was ready.
            StartTimeoutError: If it was not ready within its start timeout.
            DuplicateServiceError: If its name was taken.
            TimeoutError: If it is not ready after *timeout*.
            StoppedError: If *stop* is set meanwhile.
        """
        self._readiness.wait(timeout, stop=stop)

    async def ready(self) -> None:
        """wait_ready() in a coroutine, without a timeout."""
        await self._readiness


def spawn(
    scope: Scope[ServiceTask], service: Service, target: Target, done: Chan[TaskDone]
) -> ServiceTask:
    """Spawn *service*'s task in *scope*, its end sent on *done*."""
    readiness: Promise[None] = Promise()
    job = run_async if isinstance(service, AsyncService) else run_sync
    task = scope.spawn(
        job, service, readiness, name=service.name, target=target, done=done
    )
    task._readiness = readiness
    return task
