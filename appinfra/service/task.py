# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task: the Task its spawn returns, and whether it is ready."""

from __future__ import annotations

import time

from ..runtime import (
    Chan,
    ChanClosedError,
    ChanReply,
    Scope,
    StopSignal,
    Target,
    Task,
    TaskDone,
)
from .base import AsyncService, Service
from .errors import DuplicateServiceError, NotReadyError
from .lifecycle import run_async, run_sync
from .manager import Request, WaitReady


class ServiceTask(Task):
    """The task a service runs as: its stop, state, result and error are the
    task's; it adds whether the service is ready, as its Services knows it.

    Its name is the service's. A task a service's run spawns through
    this_task() is one too, of no service: waiting for it to be ready raises
    TypeError.
    """

    # The manager's requests: set on a service's handle as it is spawned
    _requests: Chan[Request] | None = None

    def wait_ready(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> None:
        """Wait up to *timeout* seconds for the service to be ready.

        Raises:
            NotReadyError: If it will not be ready: its task ended before it
                was, caused by how it ended; or as one of these subclasses:
            StartTimeoutError: It was not ready within its start timeout and
                is being stopped for it; once its task has ended, NotReadyError
                caused by that stop.
            DuplicateServiceError: Its name was taken.
            TimeoutError: If it is not ready after *timeout*.
            StoppedError: If *stop* is set meanwhile.
            TypeError: If it is not a service's task.
        """
        requests = self._requests_of()
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            ready = requests.call(self._wait_ready_request, timeout, stop=stop)
        except ChanClosedError:
            ready = False  # the manager is gone: its stop ends the task
        if ready:
            return
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        if not self.join(left, stop=stop):
            raise TimeoutError(f"service {self.name} not ready after {timeout}s")
        self._raise_not_ready()

    async def await_ready(self) -> None:
        """wait_ready() in a coroutine, without a timeout."""
        requests = self._requests_of()
        try:
            ready = await requests.acall(self._wait_ready_request)
        except ChanClosedError:
            ready = False
        if not ready:
            await self.ajoin()
            self._raise_not_ready()

    def _wait_ready_request(self, reply: ChanReply[bool]) -> WaitReady:
        """The request to answer *reply* once the service is ready, or ended."""
        return WaitReady(self.id, reply)

    def _requests_of(self) -> Chan[Request]:
        """The manager's requests; TypeError for a task that is not a service's."""
        if self._requests is None:
            raise TypeError(f"task {self.id} is not a service: it has no readiness")
        return self._requests

    def _raise_not_ready(self) -> None:
        """Raise why the task, ended, never was ready: its refusal as it is,
        else a NotReadyError caused by its outcome."""
        try:
            self.wait(0)
        except DuplicateServiceError:
            raise
        except BaseException as e:
            raise NotReadyError(self._service_name()) from e
        raise NotReadyError(self._service_name())

    def _service_name(self) -> str:
        """The name of its service: its task's name."""
        assert self.name is not None, "a service's task is named after it"
        return self.name


def spawn(
    scope: Scope[ServiceTask],
    service: Service,
    target: Target,
    requests: Chan[Request],
    done: Chan[TaskDone],
) -> ServiceTask:
    """Spawn *service*'s task in *scope*, joining the manager on *requests*,
    its end sent on *done*."""
    job = run_async if isinstance(service, AsyncService) else run_sync
    task = scope.spawn(
        job, service, requests, name=service.name, target=target, done=done
    )
    task._requests = requests
    return task
