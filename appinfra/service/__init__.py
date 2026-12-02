# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services, and the runtime that runs them.

- Service: WHAT to run (definition, config, behavior)
- Runtime: the entry point. spawn() takes services in any order and from any
  thread and runs each as one appinfra.runtime task (a thread, the event
  loop, or a process of its own, from the service's kind), once its
  ``depends_on`` run; stop() stops them in reverse start order
- Runner: a service's state in the Runtime, and the hooks told of it
- Restarter: spawns a service again after it fails, per a RestartPolicy

A Service implements run(), which returns once ``self.stopping`` is set. Two
subclasses work differently:
- ScheduledService: the runner calls tick() every interval seconds
- AsyncService: run() is a coroutine; it runs as a task on the runtime's event
  loop, shared by every async service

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

spawn() returns the service's runner; ``runner.on_state_change(hook)``
observes its transitions.
"""

from ..runtime import StopToken
from .base import AsyncService, ScheduledService, Service
from .errors import (
    ChildFailedError,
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
    "ChildFailedError",
    "InvalidTransitionError",
]
