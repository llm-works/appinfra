# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services, and the runtime that runs them.

- Service: what to run; run() returns once ``self.stopping`` is set.
  ScheduledService has tick() called every interval, AsyncService's run()
  is a coroutine
- Runtime: spawn() runs each service as one appinfra.runtime task once its
  ``depends_on`` run; stop() stops them in reverse start order
- Runner: a service's state in the Runtime, and the hooks told of it
- Restarter: spawns a service again after it fails, per a RestartPolicy

Usage:
    from appinfra.service import Restarter, RestartPolicy, Runtime, Service

    class MyService(Service):
        def __init__(self, lg: Logger) -> None:
            self._lg = lg

        @property
        def name(self) -> str:
            return "myservice"

        @property
        def depends_on(self) -> list[str]:
            return ["database"]

        def run(self) -> None:
            self.stopping.wait()  # Block until stopped

    with Runtime(lg) as rt:
        svc = rt.spawn(MyService(lg))   # starts once "database" runs
        Restarter(rt, RestartPolicy(max_retries=5)).spawn(Database(lg, cfg))
        rt.spawn(Indexer(lg), isolate=True)  # a process of its own
        rt.ready(svc)
        run_application()
"""

from ..runtime import StopToken
from .base import AsyncService, ScheduledService, Service
from .errors import (
    CycleError,
    DependencyNotRunningError,
    Error,
    HealthTimeoutError,
    InvalidTransitionError,
    RunError,
    SetupError,
)
from .restarter import Restarter
from .runner import Runner
from .runtime import Runtime
from .state import RestartPolicy, State, StateHook

__all__ = [
    # Core classes
    "Service",
    "ScheduledService",
    "AsyncService",
    "Runner",
    "Runtime",
    "Restarter",
    # State management
    "State",
    "RestartPolicy",
    "StateHook",
    "StopToken",
    # Errors
    "Error",
    "CycleError",
    "SetupError",
    "RunError",
    "HealthTimeoutError",
    "DependencyNotRunningError",
    "InvalidTransitionError",
]
