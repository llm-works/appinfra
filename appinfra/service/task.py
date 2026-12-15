# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task: the Task its spawn returns, and whether it is ready."""

from __future__ import annotations

from ..runtime import (
    Chan,
    ChanRecv,
    Promise,
    Scope,
    StopSignal,
    Target,
    Task,
    TaskDone,
    aselect,
    select,
)
from .base import AsyncService, Service
from .errors import DuplicateServiceError, NotReadyError, StartTimeoutError
from .lifecycle import run_async, run_sync
from .manager import Join, Readiness

# What a handle keeps once it has seen its service ready, in place of the
# readiness it was given: settled, and shared
_READY: Readiness = Promise()
_READY.settle(None)


class ServiceTask(Task):
    """The task a service runs as: its stop, state, result and error are the
    task's; it adds whether the service is ready.

    Its name is the service's. A task a service's run spawns through
    this_task() is one too, of no service: waiting for it to be ready raises
    TypeError.
    """

    # Set on a service's handle as it is spawned
    _ready: Readiness | None = None

    def wait_ready(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> None:
        """Wait up to *timeout* seconds for the service to be ready.

        Raises:
            NotReadyError: If it will not be ready: its task ended before it
                was, caused by how it ended; or as one of these subclasses:
            StartTimeoutError: It was not ready within its start timeout, and
                is stopped for it.
            DuplicateServiceError: Its name was taken.
            TimeoutError: If it is not ready after *timeout*.
            StoppedError: If *stop* is set meanwhile.
            TypeError: If it is not a service's task.
        """
        ready = self._readiness_of()
        with self.ended() as end:
            try:
                select(ChanRecv(ready), ChanRecv(end), timeout=timeout, stop=stop)
            except TimeoutError:
                name = self._service_name()
                raise TimeoutError(
                    f"service {name} not ready after {timeout}s"
                ) from None
        self._raise_unless_ready(ready)
        self._ready = _READY  # its own, settled, is let go

    async def await_ready(self) -> None:
        """wait_ready() in a coroutine, without a timeout."""
        ready = self._readiness_of()
        with self.ended() as end:
            await aselect(ChanRecv(ready), ChanRecv(end))
        self._raise_unless_ready(ready)
        self._ready = _READY  # its own, settled, is let go

    def _readiness_of(self) -> Readiness:
        """Its readiness; TypeError for a task that is not a service's."""
        if self._ready is None:
            raise TypeError(f"task {self.id} is not a service: it has no readiness")
        return self._ready

    def _raise_unless_ready(self, ready: Readiness) -> None:
        """Return if *ready* says the service is ready, else raise why it will
        not be: its start timeout, or how its task ended first."""
        if not ready.is_settled():
            self._raise_not_ready()
        timed_out = ready.wait(0)
        if timed_out is not None:
            raise StartTimeoutError(self._service_name(), timed_out.timeout)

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
    joins: Chan[Join],
    done: Chan[TaskDone],
) -> ServiceTask:
    """Spawn *service*'s task in *scope*, joining the manager on *joins*,
    its end sent on *done*."""
    ready: Readiness = Promise()
    job = run_async if isinstance(service, AsyncService) else run_sync
    task = scope.spawn(
        job, service, [ready], joins, name=service.name, target=target, done=done
    )
    task._ready = ready
    return task
