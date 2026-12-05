# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services, and the manager that runs them on a runtime it is given.

- Service: what to run (also ScheduledService, AsyncService)
- Services: runs each service spawned into it, as a task on a spawner, once
  its ``depends_on`` run; one manager task keeps their state
- Handle: a spawned service, as its caller or the run that spawned it holds it
- WorkerHooks: a Scheduler's hooks for services on its workers; HealthConfig,
  how each process's monitor probes health checks

Usage:
    with Runtime(lg) as rt:
        with Services(lg, rt, on=rt, stop_timeout=5.0) as services:
            svc = services.spawn(MyService(lg))  # starts once its depends_on run
            svc.ready(timeout=10.0)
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
from .handles import Handle
from .hooks import WorkerHooks
from .monitor import HealthConfig
from .services import Services
from .state import RestartPolicy, State, StateHook

__all__ = [
    # Core classes
    "Service",
    "ScheduledService",
    "AsyncService",
    "Services",
    "Handle",
    "WorkerHooks",
    "HealthConfig",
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
