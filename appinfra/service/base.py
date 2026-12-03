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
    """Base class for service definitions.

    A Service defines WHAT to run: configuration and behavior. The Runtime
    runs it as one appinfra.runtime task, setup(), run() and teardown() in
    turn, and keeps its state in a Runner.

    A plain Service implements run(), which holds its thread, or process, until
    the service is stopped. Two subclasses work differently:
    - ScheduledService: its run() is the tick loop, calling tick() every
      interval seconds until the service is stopped
    - AsyncService: run() is a coroutine; many of them run as tasks on one
      event loop, and one waiting on an await holds no thread

    Lifecycle methods, common to all services:
    - setup(): Initialize resources, validate config
    - teardown(): Cleanup resources
    - is_healthy(): Check if ready to serve

    Example:
        class Database(Service):
            def __init__(self, lg: Logger, config: DBConfig) -> None:
                self._lg = lg
                self._config = config
                self._pool: Pool | None = None

            @property
            def name(self) -> str:
                return "database"

            def setup(self) -> None:
                if not self._config.host:
                    raise SetupError(self.name, "host required")

            def run(self) -> None:
                self._pool = create_pool(self._config)
                self._lg.info("database pool created")
                self.stopping.wait()  # Block until stopped

            def teardown(self) -> None:
                if self._pool:
                    self._pool.close()

            def is_healthy(self) -> bool:
                return self._pool is not None and self._pool.is_connected()
    """

    _lg: Logger
    """Logger instance. Set by subclass __init__, and in a process of its own by
    the runtime."""

    stopping: StopToken
    """Set when this run of the service is to stop, and once the run has ended
    however it ended; set by the runtime before setup(), a new token for each
    start. ``stopping.child()`` derives a token stopped with it, so work the run
    starts is told to stop with it, before teardown(); stopping does not wait
    for that work.

    A synchronous run(), on its thread or in a process of its own,
    checks it (``is_set()``) or blocks on it (``wait()``) and returns once it
    is set. An AsyncService's run() never calls ``wait()``, which would block
    the loop it shares: stopping it cancels its task, and it uses the token to
    derive tokens for what it starts."""

    def spawn(self, child: Service, *, isolate: bool = False) -> Runner:
        """Spawn *child* as a child of this service's current run, as
        Runtime.spawn() spawns a service: returns its runner. The child's
        ``stopping`` derives from this run's, and it never outlives the run:
        a stop of this service stops its children with it, and the run, once
        ended, waits for them before its teardown.

        Raises:
            StoppedError: Once this service's run is told to stop, as its
                other waits raise then.
            RuntimeError: Outside the runtime's tasks: never spawned, in a
                process of its own, or on a plain thread the run started
                (its tasks, this_task().spawn()'s included, can spawn); on
                the event loop (await aspawn() there); or in setup(), before
                the run.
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
        """Do the service's work, blocking until it is stopped, or until the
        work is done.

        The runtime calls it once, and it returns once ``self.stopping`` is set;
        teardown() follows it. A run blocked on something else than the token
        releases itself when the token is stopped. A run that returns by
        itself ends the service DONE, and what it returned is its result
        (Runner.result()); one told to stop has none.
        """
        ...

    def setup(self) -> None:
        """Initialize the service.

        Called before the runner starts the service's work. Use for:
        - Validating configuration
        - Allocating resources
        - Checking prerequisites

        Raise SetupError to abort startup.
        """

    def teardown(self) -> None:
        """Cleanup the service, once its run has ended, and its children have.

        It runs on the service's task after run() returns, however run()
        ended: on its thread, in its process, or, for an async service, on a
        thread off the event loop, so it must not touch objects bound to the
        loop. Default does nothing.
        """

    def is_healthy(self) -> bool:
        """Check if service is ready.

        Called once the service's work has been started, to determine when it
        is ready; for an AsyncService, possibly before run() has taken its
        first step. Runner waits for this before reporting RUNNING state.

        Returns:
            True if service is ready, False otherwise.
        """
        return True


class AsyncService(Service):
    """Service whose run() is a coroutine.

    The runtime runs it as a task on its event loop, alongside many others:
    while run() waits on an await, the service holds no thread. It stays on
    that loop for its lifetime. Stopping it cancels the task, raising
    CancelledError at the await it is parked on: run() cannot be
    @uninterrupted, and a service whose run() is marked so is refused when
    spawned. Isolated, it runs on the loop of its own process.

    run() must not call anything that blocks without awaiting: that stalls
    every service on the loop. Run blocking code through asyncio.to_thread().
    Open clients bound to the loop in run() and close them in its finally:
    setup() and teardown() run on threads, off the loop.

    Example:
        class Doubler(AsyncService):
            def __init__(self, lg: Logger, requests: Chan[tuple[int, Chan[int]]]) -> None:
                self._lg = lg
                self._requests = requests

            @property
            def name(self) -> str:
                return "doubler"

            async def run(self) -> None:
                async for value, reply in self._requests:
                    await reply.asend(value * 2)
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
    is stopped: ticks start interval plus tick() time apart. An exception from
    tick() fails the service. A subclass implements tick() and keeps run():
    the Runtime refuses one that overrides it.

    Example:
        class MetricsCollector(ScheduledService):
            interval = 60.0  # Collect every minute

            def __init__(self, lg: Logger) -> None:
                self._lg = lg

            @property
            def name(self) -> str:
                return "metrics"

            def tick(self) -> None:
                metrics = collect_metrics()
                send_to_server(metrics)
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
