# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a manager of services on a runtime it is given."""

from __future__ import annotations

import atexit
import time
from types import TracebackType
from typing import Any

from ..log import Logger
from ..runtime import Chan, NotRunningError, Runtime, Spawner, Task
from .base import Service
from .handles import Handle, check_timeout
from .manager import Manager
from .messages import Op, ask
from .monitor import DEFAULT_HEALTH, HealthConfig


class Services:
    """Runs services on *on*, a spawner, each as one task; the manager is one more,
    on *rt*. Leaving its ``with`` block stops them, last started first.

    A health check (is_healthy()) is probed by one monitor per process, as
    *health* says. A Scheduler given as *on* needs hooks=WorkerHooks(), which
    starts one in each of its workers.
    """

    def __init__(
        self,
        lg: Logger,
        rt: Runtime,
        on: Spawner,
        stop_timeout: float,
        *,
        health: HealthConfig = DEFAULT_HEALTH,
    ) -> None:
        check_timeout(stop_timeout)
        self._lg = lg
        self._stop_timeout = stop_timeout
        self._inbox: Chan[Any] = Chan(None)
        manager = Manager(lg, on, self._inbox, health)
        self._task: Task = rt.spawn(manager.run, name="services")
        # Registered after the runtime's own hook, so run before it: the
        # services stop in order before the runtime stops every task at once
        atexit.register(self.close)

    def spawn(self, service: Service) -> Handle:
        """Run *service*, started once its dependencies run.

        Raises:
            NotRunningError: Once the services are stopping.
            ValueError: If its name is in use.
            CycleError: If its dependencies lead back to it.
        """
        record = ask(self._inbox, Op.SPAWN, service)
        return Handle(self._inbox, record.key, record.name, None, record)

    def ready(self, *handles: Handle, timeout: float) -> None:
        """Wait until every one of *handles* has come up, *timeout* seconds in all;
        raises as Handle.ready()."""
        check_timeout(timeout)
        deadline = time.monotonic() + timeout
        for handle in handles:
            handle.ready(max(0.0, deadline - time.monotonic()))

    def close(self) -> None:
        """Stop every service, last started first; wait for the manager to end."""
        atexit.unregister(self.close)
        try:
            ask(self._inbox, Op.SHUTDOWN, self._stop_timeout)
        except NotRunningError:
            return  # closed already
        self._task.join()

    def __enter__(self) -> Services:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
