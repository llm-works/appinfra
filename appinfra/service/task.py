# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's task: the Task its spawn returns, and whether it is ready."""

from __future__ import annotations

from typing import Any

from ..runtime import (
    After,
    Chan,
    ChanRecv,
    Scope,
    StopSignal,
    Task,
    TaskDone,
    aselect,
    select,
)
from .base import AsyncService
from .errors import NotReadyError
from .lifecycle import as_is, run, run_on_sync_lane
from .messages import READY, Launch, Message, Readiness


class ServiceTask(Task):
    """A run of a service, named after it: a Task that also tells whether
    the service is ready. A task a run spawns through this_task() is one too,
    of no service, with no readiness."""

    # Set on a service's handle as it is spawned
    _ready: Readiness | None = None

    def wait_ready(
        self, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> None:
        """Wait up to *timeout* seconds for the service to be ready.

        Raises:
            NotReadyError: If it will not be: caused by how its task ended, or
                a subclass saying why (a refusal).
            TimeoutError: If it is not ready in time.
            StoppedError: If *stop* is set meanwhile.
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
        self._ready = READY  # its own, settled, is let go

    async def await_ready(self) -> None:
        """wait_ready() in a coroutine, without a timeout."""
        ready = self._readiness_of()
        with self.ended() as end:
            await aselect(ChanRecv(ready), ChanRecv(end))
        self._raise_unless_ready(ready)
        self._ready = READY  # its own, settled, is let go

    def _readiness_of(self) -> Readiness:
        """Its readiness; TypeError for a task that is not a service's."""
        if self._ready is None:
            raise TypeError(f"task {self.id} is not a service: it has no readiness")
        return self._ready

    def _raise_unless_ready(self, ready: Readiness) -> None:
        """Return if *ready* says ready, else raise why the service is not."""
        if not ready.is_settled():
            self._raise_not_ready()
        ready.wait(0)  # a refusal raises

    def _raise_not_ready(self) -> None:
        """Raise a NotReadyError caused by how the ended task ended."""
        try:
            self.wait(0)
        except BaseException as e:
            raise NotReadyError(self._service_name()) from e
        raise NotReadyError(self._service_name())

    def _service_name(self) -> str:
        """The name of its service: its task's name."""
        assert self.name is not None, "a service's task is named after it"
        return self.name


def spawn(
    gate: After,
    scope: Scope[ServiceTask],
    launch: Launch,
    ready: Readiness,
    inbox: Chan[Message],
    done: Chan[TaskDone],
) -> ServiceTask:
    """Spawn the task of *launch*'s service in *scope* through *gate*, with
    *ready* its readiness."""
    service, target = launch.service, launch.target
    call: tuple[Any, ...]
    # The same lifecycle either way; a sync service is placed as sync work
    if isinstance(service, AsyncService):
        call = (run, service, launch.id, [ready], inbox, as_is)
    else:
        call = (run_on_sync_lane, service, launch.id, [ready], inbox)
    task = gate.spawn(*call, name=service.name, target=target, done=done, scope=scope)
    task._ready = ready
    return task
