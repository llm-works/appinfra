# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services, and the runtime that runs them.

- Service: what to run (also ScheduledService, AsyncService)
- Runtime: runs each service spawned into it once its ``depends_on`` run
- Runner: a service's state in the Runtime, and the hooks told of it
- Restarter: spawns a service again after it fails, per a RestartPolicy

Usage:
    with Runtime(lg) as rt:
        svc = rt.spawn(MyService(lg))  # starts once its depends_on run
        Restarter(rt, RestartPolicy(max_retries=5)).spawn(Database(lg, cfg))
        rt.spawn(Indexer(lg), isolate=True)  # a process of its own
        rt.ready(svc)
        run_application()
"""

from ..runtime import NotRunningError, StopToken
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
    "NotRunningError",
]
