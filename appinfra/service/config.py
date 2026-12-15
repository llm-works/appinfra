# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services configuration."""

from __future__ import annotations

from dataclasses import dataclass

from ..runtime import Target


@dataclass(frozen=True)
class Config:
    """How a Services runs its services."""

    start_timeout: float = 30.0
    """Seconds a service has to be ready, from its run's start once each service it
    depends on is ready (not counting a wait for a worker); past them it is stopped.
    One still waiting this long after its spawn on services not started (not spawned,
    refused, or waiting for a worker) is logged."""

    stop_timeout: float = 30.0
    """Seconds a stop of the Services takes at most. Its services stop in reverse
    dependency order: each, once those depending on it have ended, gets an equal
    share of the time left with each level it depends on, and is killed past it."""

    target: Target = Target.SCHED
    """Where a service's task runs: by default in a worker of the runtime's spawner,
    which a runtime built without ``spawner=`` lacks; Target.LOCAL needs none."""

    def __post_init__(self) -> None:
        for field in ("start_timeout", "stop_timeout"):
            value = getattr(self, field)
            if not value > 0:
                raise ValueError(f"{field} must be > 0, got {value!r}")
