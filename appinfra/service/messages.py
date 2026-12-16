# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager is told, by a spawn and by a service's run, and
a run's readiness. A run sends its messages from its worker's process."""

from __future__ import annotations

from dataclasses import dataclass

from ..runtime import ChanReply, Promise, Target, Task
from .base import Service
from .restart import RestartPolicy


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


@dataclass(frozen=True, slots=True)
class Launch:
    """A service as spawned: where its runs go, and its restart policy."""

    service: Service
    target: Target
    restart: RestartPolicy | None


@dataclass(frozen=True)
class Spawned:
    """A service's task, *task_id*, was spawned under *name*, pending until
    *go* is settled: once each service named in *depends_on* is ready.
    *ready* is its readiness; *launch*, what a restart spawns again."""

    task_id: int
    name: str
    depends_on: tuple[str, ...]
    go: Promise[None]
    ready: Readiness
    launch: Launch


@dataclass(frozen=True)
class Started:
    """The run of task *task_id* has begun: its start deadline runs from now."""

    task_id: int


@dataclass(frozen=True)
class Ready:
    """The service of task *task_id* announced itself ready."""

    task_id: int


@dataclass(frozen=True)
class Current:
    """Asks for the task holding *name*, answered on *reply*: if *after* (a
    task id) holds it, the next once it has ended; None if none will."""

    name: str
    after: int | None
    reply: ChanReply[Task | None]


# What the manager is told: by a spawn, by a service's run, and by a lookup
Message = Spawned | Started | Ready | Current
