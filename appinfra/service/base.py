# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service base class, and the scheduled and async services."""

from __future__ import annotations

import contextvars
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Protocol

from ..log import Logger
from ..runtime import StopToken

if TYPE_CHECKING:  # runner.py imports this module: a plain import cycles
    from .runner import Runner


class _ChildSpawner(Protocol):
    """What the runtime gives each service it runs, for its run to spawn
    children through: one for all of them, told which service spawns."""

    def spawn(self, parent: Service, child: Service, isolate: bool) -> Runner:
        """Spawn *child* as a child of *parent*'s run."""
        ...

    async def aspawn(self, parent: Service, child: Service, isolate: bool) -> Runner:
        """spawn(), awaited on the event loop."""
        ...


# The runtime's spawn handle: set once, in the context its services' tasks are
# spawned in and copy, as the tasks their runs spawn copy theirs; at no cost
# per task. A plain thread the run starts, or a process of its own, has none
_SPAWNER: contextvars.ContextVar[_ChildSpawner] = contextvars.ContextVar(
    "appinfra_service_spawner"
)


class Service(ABC):
    """Base class for service definitions: what to run. The Runtime runs it
    as one appinfra.runtime task, setup(), run() and teardown() in turn, and
    keeps its state in a Runner.

    run() holds its thread, or process, until ``self.stopping`` is set.
    is_healthy() says whether it is ready to serve. See the package
    docstring for an example, and docs/api/service.md.
    """

    _lg: Logger
    """Logger instance. Set by subclass __init__, and in a process of its own by
    the runtime."""

    stopping: StopToken
    """Set when this run of the service is to stop; a new token for each
    start, set by the runtime before setup(). A synchronous run() checks it
    or blocks on it; an AsyncService's run() is cancelled instead, and never
    calls ``wait()``. ``stopping.child()`` derives a token stopped with it."""

    def spawn(self, child: Service, *, isolate: bool = False) -> Runner:
        """Spawn *child* as a child of this service's current run, and return
        its runner. The child never outlives the run: it stops with this
        service, and the run waits for it before its teardown.

        Raises:
            StoppedError: Once this service's run is told to stop.
            RuntimeError: Outside the run's tasks, in setup(), in a process
                of its own, or on the event loop (await aspawn() there).
            And as Runtime.spawn() raises.
        """
        return self._children_spawner().spawn(self, child, isolate)

    async def aspawn(self, child: Service, *, isolate: bool = False) -> Runner:
        """spawn(), for an AsyncService's run: awaits the runtime instead of
        blocking the event loop it shares.

        Raises:
            As spawn().
        """
        return await self._children_spawner().aspawn(self, child, isolate)

    def _children_spawner(self) -> _ChildSpawner:
        """The handle spawn() goes through: the runtime's whose task calls.

        Raises:
            RuntimeError: If there is none: the call is not in a runtime here.
        """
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
        """Names of services this depends on.

        Override to declare dependencies. Dependencies are started first
        and guaranteed to be healthy before this service starts.
        """
        return []

    @abstractmethod
    def run(self) -> Any:
        """Do the service's work, returning once ``self.stopping`` is set, or
        when the work is done: the service then ends DONE, with what run()
        returned as its result (Runner.result())."""
        ...

    def setup(self) -> None:
        """Initialize the service, before run(): validate config, allocate
        resources. Raise SetupError to abort startup."""

    def teardown(self) -> None:
        """Clean up, once the run and its children have ended, however run()
        ended. For an async service it runs on a thread, off the event loop.
        Default does nothing."""

    def is_healthy(self) -> bool:
        """True once the service is ready: the Runner reports RUNNING then.
        Called once run() is started, for an AsyncService possibly before
        its first step."""
        return True


class AsyncService(Service):
    """Service whose run() is a coroutine.

    It runs as a task on the runtime's event loop, or, isolated, on the loop
    of its own process. Stopping it cancels the task: run() cannot be
    @uninterrupted. run() must not block without awaiting (use
    asyncio.to_thread()); setup() and teardown() run on threads, off the
    loop, so clients bound to the loop are opened and closed in run().
    """

    # A coroutine, unlike Service.run(): it runs on an event loop, the
    # runtime's or, isolated, its process's
    @abstractmethod
    async def run(self) -> Any:
        """Do the service's work until it returns or is cancelled; what it
        returns is its result, as for Service.run()."""
        ...


class ScheduledService(Service):
    """Service that runs on a schedule.

    Its run() calls tick(), then waits ``interval`` seconds, until the service
    is stopped. An exception from tick() fails the service. A subclass
    implements tick() and keeps run(): the Runtime refuses one that
    overrides it.
    """

    interval: float = 1.0
    """Seconds from the end of one tick() to the start of the next."""

    @abstractmethod
    def tick(self) -> None:
        """Execute one iteration of work.

        Should complete quickly and not block.
        """
        ...

    def run(self) -> None:
        """tick(), then wait ``interval`` seconds, until ``stopping`` is set; an
        exception from tick() ends the run with it."""
        while not self.stopping.is_set():
            self.tick()
            self.stopping.wait(self.interval)
