# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a set of services, and the task that manages them."""

from __future__ import annotations

from ..runtime import Chan, Scope, Spawner, Target, Task, TaskDone, this_task
from .base import Service
from .config import Config
from .manager import Request, manage
from .task import ServiceTask, spawn


class Services(Task):
    """A set of services, and the task that manages them: a service runs once
    its name is free, and one not ready within the start timeout is stopped.
    cancel() stops every service, killing those still running after the stop
    timeout; then wait() returns.

    Example (*rt* built with ``spawner=``, for the default SCHED target):
        services = Services.start(rt, Config())
        services.spawn(Api(lg)).wait_ready(10.0)
        services.cancel().join()
    """

    # Set on the handle as it is started
    _requests: Chan[Request]
    _ends: Chan[TaskDone]
    _services: Scope[ServiceTask]
    _target: Target

    @classmethod
    def start(cls, spawner: Spawner, config: Config) -> Services:
        """Start the manager task on *spawner*, a Runtime as a rule. The
        manager runs through it as the services do: a Pool gives it one of
        its slots while it runs, so a pool of N runs at most N-1 services."""
        requests: Chan[Request] = Chan(None)
        ends: Chan[TaskDone] = Chan(None)
        services = Scope(spawner, task_type=ServiceTask, timeout=config.stop_timeout)
        manager = Scope(spawner, task_type=cls).spawn(
            _manage,
            requests,
            ends,
            services,
            config.start_timeout,
            name="services",
            target=Target.LOCAL,
        )
        manager._requests, manager._ends = requests, ends
        manager._services, manager._target = services, config.target
        return manager

    def spawn(self, service: Service) -> ServiceTask:
        """Spawn *service*'s task; it is returned at once, before it is ready.

        Raises:
            RuntimeError: Once the Services has stopped.
        """
        return spawn(self._services, service, self._target, self._requests, self._ends)


def _manage(
    requests: Chan[Request],
    ends: Chan[TaskDone],
    services: Scope[ServiceTask],
    start_timeout: float,
) -> None:
    """The manager task's function."""
    me = this_task()
    manage(me.lg, requests, ends, services, start_timeout, me.stop)
