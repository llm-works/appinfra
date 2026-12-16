# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a set of services, and the task that manages them."""

from __future__ import annotations

import time
from typing import TypeVar

from ..runtime import (
    After,
    Chan,
    ChanClosedError,
    Promise,
    Scope,
    Spawner,
    Target,
    Task,
    TaskDone,
    this_task,
)
from .base import Service
from .config import Config
from .errors import NotReadyError
from .manager import manage
from .messages import Current, Launch, Message, Readiness, Spawned
from .restart import RestartPolicy
from .task import ServiceTask, spawn

T = TypeVar("T")


class Services(Task):
    """A set of services, and the task that manages them, their supervisor: a
    service runs once its name is free and each service in its depends_on is
    ready, one not ready within the start timeout is stopped, and one whose
    run ended is run again as its restart policy says. cancel() stops every
    service, each before those it depends on, within the stop timeout: each
    is killed once its share of it has passed (see Config.stop_timeout); then
    wait() returns.

    Example (*rt* built with ``spawner=``, for the default SCHED target):
        services = Services.start(rt, Config())
        services.spawn(Api(lg)).wait_ready(10.0)
        services.cancel().join()
    """

    # Set on the handle as it is started
    _inbox: Chan[Message]
    _ends: Chan[TaskDone]
    _services: Scope[ServiceTask]
    _target: Target

    @classmethod
    def start(cls, spawner: Spawner, config: Config) -> Services:
        """Start the manager task on *spawner*, a Runtime as a rule. The
        manager runs through it as the services do: a Pool gives it one of
        its slots while it runs, so a pool of N runs at most N-1 services."""
        inbox: Chan[Message] = Chan(None)
        ends: Chan[TaskDone] = Chan(None)
        # No timeout of its own: the manager closes it within the stop timeout
        services = Scope(spawner, task_type=ServiceTask, timeout=0)
        manager = Scope(spawner, task_type=cls).spawn(
            _manage,
            inbox,
            ends,
            services,
            config,
            name="services",
            target=Target.LOCAL,
        )
        manager._inbox, manager._ends = inbox, ends
        manager._services, manager._target = services, config.target
        return manager

    def spawn(
        self,
        service: Service,
        *,
        target: Target | None = None,
        restart: RestartPolicy | None = None,
    ) -> ServiceTask:
        """Spawn *service*'s task; it is returned at once, before it is ready,
        and starts once each service it depends on is ready. Its runs go to
        *target*, run again as *restart* says; each None for the service's
        own attribute, then the Config's target, or no restart.

        Raises:
            RuntimeError: Once the Services has stopped.
            TypeError: If its depends_on is not a sequence of names, or its
                restart not a RestartPolicy.
        """
        launch = Launch(
            service,
            _or(target, _or(service.target, self._target)),
            _or(restart, service.restart),
        )
        if not isinstance(launch.restart, RestartPolicy | None):
            raise TypeError(f"restart must be a RestartPolicy, not {launch.restart!r}")
        task, msg = _launch(self._services, self._inbox, self._ends, launch)
        try:
            self._inbox.post(msg)
        except ChanClosedError:  # the manager is stopping the services
            task.cancel()
            raise RuntimeError("the Services has stopped") from None
        return task

    def current(
        self,
        name: str,
        *,
        after: ServiceTask | None = None,
        timeout: float | None = None,
    ) -> ServiceTask | None:
        """The task running service *name*; with *after*, the one after that
        task, waiting for it while a restart is due. None if none runs nor
        will, or the Services has stopped.

        Raises:
            TimeoutError: If the answer did not come within *timeout*.
        """
        after_id = None if after is None else after.id
        try:
            task: Task | None = self._inbox.call(
                lambda r: Current(name, after_id, r), timeout
            )
        except ChanClosedError:
            return None
        assert task is None or isinstance(task, ServiceTask), "of the services"
        return task

    def wait_ready(self, name: str, timeout: float | None = None) -> ServiceTask:
        """Wait up to *timeout* seconds for service *name* to be ready,
        through its restarts; the task of the run that is.

        Raises:
            NotReadyError: If no run will be ready, caused by how the last ended.
            TimeoutError: If none is ready in time.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        task = self.current(name, timeout=_left(deadline))
        while task is not None:
            try:
                task.wait_ready(_left(deadline))
                return task
            except NotReadyError as e:
                last = e
            task = self.current(name, after=task, timeout=_left(deadline))
            if task is None:
                raise last
        raise NotReadyError(name)


def _launch(
    scope: Scope[ServiceTask],
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    launch: Launch,
) -> tuple[ServiceTask, Spawned]:
    """Spawn a run of *launch*'s service pending, held by a gate; its task,
    and the Spawned that tells the manager of it."""
    service = launch.service
    depends_on = _depends_on(service)  # before the spawn: may raise
    go: Promise[None] = Promise()
    ready: Readiness = Promise()
    gate = After(scope, go)
    task = spawn(gate, service, ready, launch.target, inbox, ends)
    return task, Spawned(task.id, service.name, depends_on, go, ready, launch)


def _or(value: T | None, fallback: T) -> T:
    """*value*, or *fallback* if it is None."""
    return fallback if value is None else value


def _depends_on(service: Service) -> tuple[str, ...]:
    """*service*'s depends_on, checked: TypeError unless a sequence of names."""
    depends_on = service.depends_on
    if isinstance(depends_on, str | bytes):
        raise TypeError(f"depends_on must be a sequence of names, not {depends_on!r}")
    names = tuple(depends_on)
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"depends_on must hold names (str), got {name!r}")
    return names


def _left(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, 0 once passed; None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _manage(
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    services: Scope[ServiceTask],
    config: Config,
) -> None:
    """The manager task's function."""
    me = this_task()

    def respawn(launch: Launch) -> Spawned:
        """Spawn the next run of *launch*'s service."""
        return _launch(services, inbox, ends, launch)[1]

    manage(me.lg, inbox, ends, services, config, me.stop, respawn)
