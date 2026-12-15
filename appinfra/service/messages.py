# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager is told, by a spawn and by a service's run, and
a run's readiness. A run sends its messages from its worker's process."""

from __future__ import annotations

from dataclasses import dataclass

from ..runtime import Promise


@dataclass(frozen=True)
class TimedOut:
    """A run not ready within its start timeout, *timeout* seconds."""

    timeout: float


# A run's readiness: None once the service is ready; else TimedOut, or failed
# with a refusal error
Readiness = Promise[TimedOut | None]

# A readiness settled ready, shared: what saw a run ready keeps it in place of
# the run's own
READY: Readiness = Promise()
READY.settle(None)


@dataclass(frozen=True)
class Spawned:
    """A service's task, *task_id*, was spawned under *name*, pending until
    *go* is settled: once each service named in *depends_on* is ready.
    *ready* is its readiness."""

    task_id: int
    name: str
    depends_on: tuple[str, ...]
    go: Promise[None]
    ready: Readiness


@dataclass(frozen=True)
class Started:
    """The run of task *task_id* has begun: its start deadline runs from now."""

    task_id: int


@dataclass(frozen=True)
class Ready:
    """The service of task *task_id* announced itself ready."""

    task_id: int


# What the manager is told: by a spawn, and by a service's run
Message = Spawned | Started | Ready
