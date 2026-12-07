# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service base class, and the scheduled and async services."""

from __future__ import annotations

import contextvars
from abc import ABC, abstractmethod
from typing import Any, Protocol

from ..log import Logger
from ..runtime import StopToken
from .handles import Handle


class _ChildSpawner(Protocol):
    """What a service's run spawns its children through."""

    service: Service  # the one whose run it is

    def spawn(self, child: Service) -> Handle:
        """Spawn *child* as a child of the run."""
        ...

    async def aspawn(self, child: Service) -> Handle:
        """spawn(), awaited on the event loop."""
        ...


# The run's spawner: set as its run() is called, in its task's context, which
# the tasks the run spawns copy. A plain thread the run starts has none, and
# a child's own lifecycle clears the one it copied
_SPAWNER: contextvars.ContextVar[_ChildSpawner | None] = contextvars.ContextVar(
    "appinfra_service_spawner"
)


class Service(ABC):
    """Base class for service definitions: what to run.

    Services runs setup(), run() and teardown() in turn, as one
    appinfra.runtime task.
    """

    _lg: Logger
    """Logger instance, set by the subclass's __init__."""

    stopping: StopToken
    """Set when this run of the service is to stop, and once run() has ended; a
    new token for each start."""

    def spawn(self, child: Service) -> Handle:
        """Spawn *child* as a child of this service's current run.

        The child stops with this service, and the run waits for it before
        its teardown.

        Raises:
            StoppedError: Once this service's run is told to stop.
            RuntimeError: Outside the run's tasks, in setup() or teardown(),
                or on the event loop (await aspawn() there).
            ValueError: If *child*'s name is in use, or an earlier run of the
                object has not ended.
            CycleError: If its dependencies lead back to it.
        """
        return self._children_spawner().spawn(child)

    async def aspawn(self, child: Service) -> Handle:
        """spawn(), awaited on the event loop; raises as spawn()."""
        return await self._children_spawner().aspawn(child)

    def _children_spawner(self) -> _ChildSpawner:
        """This service's run's spawner; RuntimeError outside its run's tasks."""
        spawner = _SPAWNER.get(None)
        if spawner is None or spawner.service is not self:
            raise RuntimeError(
                f"service '{self.name}' is not running here (never spawned, in "
                "another service's run, or on a plain thread its run started): "
                "it cannot spawn children"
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
        """True once the service is healthy: its state is RUNNING then.

        Must return promptly: other services' checks wait behind it.
        """
        return True


class AsyncService(Service):
    """Service whose setup(), run() and teardown() are coroutines, run as a task
    on an event loop.

    Stopping it cancels setup() or run(), not teardown(), where only a Chan wait
    ends on the stop. None of them may block without awaiting.
    """

    # Coroutines, unlike Service's: they run on an event loop
    @abstractmethod
    async def run(self) -> Any:
        """Do the service's work until it returns or is cancelled."""
        ...

    async def setup(self) -> None:  # type: ignore[override]
        """Initialize the service before run(); raise SetupError to abort startup."""

    async def teardown(self) -> None:  # type: ignore[override]
        """Clean up once the run and its children have ended, however run() ended."""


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
