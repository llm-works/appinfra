# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service base class, and the scheduled and async services."""

from __future__ import annotations

import contextvars
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Protocol

from ..log import Logger
from ..runtime import StopToken

if TYPE_CHECKING:  # handles.py's messages import this module: a plain import cycles
    from .handles import Handle


class _ChildSpawner(Protocol):
    """What the runtime gives a service's run to spawn children through."""

    def spawn(self, parent: Service, child: Service, isolate: bool) -> Handle:
        """Spawn *child* as a child of *parent*'s run."""
        ...

    async def aspawn(self, parent: Service, child: Service, isolate: bool) -> Handle:
        """spawn(), awaited on the event loop."""
        ...


# The runtime's spawn handle: set once, in the context its services' tasks are
# spawned in and copy, as the tasks their runs spawn copy theirs; at no cost
# per task. A plain thread the run starts, or a process of its own, has none
_SPAWNER: contextvars.ContextVar[_ChildSpawner] = contextvars.ContextVar(
    "appinfra_service_spawner"
)


class Service(ABC):
    """Base class for service definitions: what to run.

    Services runs setup(), run() and teardown() in turn, as one
    appinfra.runtime task, and its manager keeps the service's state.
    """

    _lg: Logger
    """Logger instance, set by the subclass's __init__."""

    stopping: StopToken
    """Set when this run of the service is to stop; a new token for each start."""

    def spawn(self, child: Service, *, isolate: bool = False) -> Handle:
        """Spawn *child* as a child of this service's current run.

        The child stops with this service, and the run waits for it before
        its teardown.

        Raises:
            StoppedError: Once this service's run is told to stop.
            RuntimeError: Outside the run's tasks, in setup(), in a process
                of its own, or on the event loop (await aspawn() there).
            And as Runtime.spawn() raises.
        """
        return self._children_spawner().spawn(self, child, isolate)

    async def aspawn(self, child: Service, *, isolate: bool = False) -> Handle:
        """spawn(), awaited on the event loop; raises as spawn()."""
        return await self._children_spawner().aspawn(self, child, isolate)

    def _children_spawner(self) -> _ChildSpawner:
        """The runtime's spawn handle; RuntimeError outside a runtime's tasks."""
        spawner = _SPAWNER.get(None)
        if spawner is None:
            raise RuntimeError(
                f"service '{self.name}' is not in a runtime here (never "
                "spawned, isolated in a process of its own, or on a plain "
                "thread its run started): it cannot spawn children"
            )
        return spawner

    @property
    def lg(self) -> Logger:
        """Logger instance."""
        return self._lg

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique service identifier."""
        ...

    @property
    def depends_on(self) -> list[str]:
        """Names of the services that must be running before this one starts."""
        return []

    @abstractmethod
    def run(self) -> Any:
        """Do the service's work, returning once ``self.stopping`` is set.

        Returning before that ends the service DONE, with the return value
        as its result (Handle.result()).
        """
        ...

    def setup(self) -> None:
        """Initialize the service before run(); raise SetupError to abort startup."""

    def teardown(self) -> None:
        """Clean up once the run and its children have ended, however run() ended."""

    def is_healthy(self) -> bool:
        """True once the service is ready: its state is RUNNING then."""
        return True


class AsyncService(Service):
    """Service whose run() is a coroutine, run as a task on an event loop.

    Stopping it cancels the task. run() must not block without awaiting;
    setup() and teardown() run on threads, off the loop.
    """

    # A coroutine, unlike Service.run(): it runs on an event loop, the
    # runtime's or, isolated, its process's
    @abstractmethod
    async def run(self) -> Any:
        """Do the service's work until it returns or is cancelled."""
        ...


class ScheduledService(Service):
    """Service whose tick() is called every ``interval`` seconds until stopped.

    An exception from tick() fails the service. A subclass implements tick()
    and must not override run().
    """

    interval: float = 1.0
    """Seconds from the end of one tick() to the start of the next."""

    @abstractmethod
    def tick(self) -> None:
        """Execute one iteration of work; should complete quickly."""
        ...

    def run(self) -> None:
        """Call tick(), then wait ``interval`` seconds, until stopped."""
        while not self.stopping.is_set():
            self.tick()
            self.stopping.wait(self.interval)
