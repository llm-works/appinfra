# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a set of services, and the task that manages them."""

from __future__ import annotations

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
from .manager import manage
from .messages import Message, Readiness, Spawned
from .task import ServiceTask, spawn


class Services(Task):
    """A set of services, and the task that manages them: a service runs once
    its name is free and each service in its depends_on is ready, and one not
    ready within the start timeout is stopped. cancel() stops every service,
    each before those it depends on, within the stop timeout: each is killed
    once its share of it has passed (see Config.stop_timeout); then wait()
    returns.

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

    def spawn(self, service: Service) -> ServiceTask:
        """Spawn *service*'s task; it is returned at once, before it is ready,
        and starts once each service it depends on is ready.

        Raises:
            RuntimeError: Once the Services has stopped.
            TypeError: If its depends_on is not a sequence of names.
        """
        depends_on = _depends_on(service)  # before the spawn: may raise
        go: Promise[None] = Promise()
        ready: Readiness = Promise()
        gate = After(self._services, go)
        task = spawn(gate, service, ready, self._target, self._inbox, self._ends)
        msg = Spawned(task.id, service.name, depends_on, go, ready)
        try:
            self._inbox.post(msg)
        except ChanClosedError:  # the manager is stopping the services
            task.cancel()
            raise RuntimeError("the Services has stopped") from None
        return task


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


def _manage(
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    services: Scope[ServiceTask],
    config: Config,
) -> None:
    """The manager task's function."""
    me = this_task()
    manage(me.lg, inbox, ends, services, config, me.stop)
