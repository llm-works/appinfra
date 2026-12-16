# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service base class, and the scheduled and async services."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, ClassVar

from ..log import Logger
from ..runtime import StopSignal, Target
from .restart import RestartPolicy


class Service(ABC):
    """Base class for service definitions: what to run.

    A Services runs setup(), run() and finalize() in turn, as one task. The
    service is ready once it calls ready(); one that does not announce it
    (announces_ready False) is ready as run() is called.

    A task its run spawns through this_task() is a sibling of the service,
    stopped as the Services closes, after its services. Tasks spawned through
    a Scope(this_task()) opened in run() stop with the service, before its
    finalize().
    """

    announces_ready: ClassVar[bool] = False
    """True for a service that calls ready() itself, within the start timeout."""

    depends_on: tuple[str, ...] = ()
    """Names of the services of its Services it starts after, once each is
    ready; it is stopped before them."""

    target: Target | None = None
    """Where its runs go when spawn() is given no target; None for its
    Services' Config.target."""

    restart: RestartPolicy | None = None
    """Its restart policy when spawn() is given none; None: no restarts."""

    _lg: Logger
    """Logger instance, set by the subclass's __init__."""

    stopping: StopSignal
    """The stop of the service's task: set when the service is to stop. Set
    on the object as its run begins."""

    # Settles the current run's readiness: set on the object as its run begins
    _announce: Callable[[], None]

    @property
    def lg(self) -> Logger:
        """Logger instance."""
        return self._lg

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique service identifier."""
        ...

    @abstractmethod
    def run(self) -> Any:
        """Do the service's work, returning once ``self.stopping`` is set; what
        it returns is the task's result."""
        ...

    def setup(self) -> None:
        """Initialize the service before run(); raise to abort the start. A
        raise is not followed by finalize(): undo partial work here."""

    def finalize(self) -> None:
        """Clean up once setup() has returned: after run(), however it ended,
        or in its place if the service was stopped before it began."""

    def ready(self) -> None:
        """Announce the service ready; a later call does nothing.

        Raises:
            RuntimeError: On a service object no run has begun on, such as
                the caller's copy of one run in a worker.
        """
        announce = getattr(self, "_announce", None)
        if announce is None:
            raise RuntimeError(f"service '{self.name}' is not running here")
        announce()


class AsyncService(Service):
    """Service whose setup(), run() and finalize() are coroutines, run as a task
    on an event loop.

    Stopping it cancels setup() or run(), not finalize(). None of them may block
    without awaiting.
    """

    # Coroutines, unlike Service's: they run on an event loop
    @abstractmethod
    async def run(self) -> Any:
        """Do the service's work until it returns or is cancelled."""
        ...

    async def setup(self) -> None:  # type: ignore[override]
        """Initialize the service before run(); raise to abort the start. A
        raise is not followed by finalize(): undo partial work here."""

    async def finalize(self) -> None:  # type: ignore[override]
        """Clean up once setup() has returned: after run(), however it ended,
        or in its place if the service was stopped before it began."""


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
