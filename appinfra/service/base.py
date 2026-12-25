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
    """What a Services runs: setup(), run() and finalize() in turn, as one
    task, ready once it calls ready() or, unless announces_ready, as run()
    is called."""

    announces_ready: ClassVar[bool] = False
    """True for a service that calls ready() itself."""

    depends_on: tuple[str, ...] = ()
    """Names of the services it starts after, once ready, and is stopped before."""

    default_target: Target | None = None
    """Where its runs go when spawn() names none; None: the runtime's default."""

    restart_policy: RestartPolicy | None = None
    """Its restart policy when spawn() is given none; None: no restarts."""

    _lg: Logger
    """Logger instance, set by the subclass: in __init__, or in setup() for a
    service that runs in another process (this_task().lg)."""

    stopping: StopSignal
    """Set when the service is to stop; set on the object as its run begins."""

    # The current run's own, set on the object as it begins: see lifecycle.py
    _announce: Callable[[], None]
    _retire: Callable[[], None]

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
        """Announce the service ready, from its run; a later call does nothing."""
        self._of_its_run("_announce")()

    def retire(self) -> None:
        """End the service for good, from its run or any thread beside it: set
        ``stopping``, and have it not restarted, however its run then ends. It
        is no cancel: nothing bounds how long that takes, and an AsyncService
        must return, or await ``stopping.stopped()``. A later call does nothing."""
        self._of_its_run("_retire")()

    def _of_its_run(self, call: str) -> Callable[[], None]:
        """The current run's *call*; RuntimeError if none has begun on this object."""
        found: Callable[[], None] | None = getattr(self, call, None)
        if found is None:
            raise RuntimeError(f"service '{self.name}' is not running here")
        return found


class AsyncService(Service):
    """Service whose setup(), run() and finalize() are coroutines on an event
    loop; a cancel interrupts setup() or run(), not finalize(). None may
    block."""

    # Coroutines, unlike Service's: they run on an event loop
    @abstractmethod
    async def run(self) -> Any:
        """Do the service's work until it returns or is cancelled."""
        ...

    async def setup(self) -> None:  # type: ignore[override]
        """As Service.setup(), a coroutine."""

    async def finalize(self) -> None:  # type: ignore[override]
        """As Service.finalize(), a coroutine."""


class ScheduledService(Service):
    """Service whose tick() is called every ``interval`` seconds until stopped;
    a tick() that raises fails it. A subclass must not override run()."""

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
