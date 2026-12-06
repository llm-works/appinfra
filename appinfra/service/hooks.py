# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What services need in each worker of a Scheduler they run on."""

from __future__ import annotations

from ..runtime import SchedulerHooks, WorkerInfo
from .monitor import DEFAULT_HEALTH, HealthConfig, start_monitor


class WorkerHooks(SchedulerHooks):
    """Starts a health monitor in each worker, as *health* says.

    Example:
        sched = Scheduler(rt, hooks=WorkerHooks())
        services = Services(lg, rt, on=sched, stop_timeout=5.0)

    An application with hooks of its own subclasses this, calling super().
    """

    def __init__(self, health: HealthConfig = DEFAULT_HEALTH) -> None:
        self._health = health

    def on_worker_setup(self, worker: WorkerInfo) -> None:
        start_monitor(self._health)
