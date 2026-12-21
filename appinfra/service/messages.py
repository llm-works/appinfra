# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Services' manager is told, by a spawn, a run, a lookup and a removal."""

from __future__ import annotations

from collections.abc import Callable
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
    """A service as spawned: where its runs go, its restart policy, and what
    makes the service of each restart (None: the same object)."""

    service: Service
    target: Target
    restart: RestartPolicy | None
    make: Callable[[], Service] | None = None


@dataclass(frozen=True)
class Spawned:
    """A service's task was spawned, pending until *go* is settled."""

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
class Stopped:
    """The run of task *task_id* ended with its stop set: never restarted."""

    task_id: int


@dataclass(frozen=True)
class Finalizing:
    """The run of task *task_id* left its run() with its stop set and is to
    finalize: *reply* is answered once the services depending on it have
    ended, as the Services stops, at once otherwise."""

    task_id: int
    reply: ChanReply[None]


@dataclass(frozen=True)
class Current:
    """Asks for the task holding *name*, or the next after task id *after*."""

    name: str
    after: int | None
    reply: ChanReply[Task | None]


@dataclass(frozen=True)
class Remove:
    """Ends service *name* for good, its run cancelled as
    Task.cancel(*timeout*) does; answered with the run cancelled, if any."""

    name: str
    timeout: float | None
    reply: ChanReply[Task | None]


@dataclass(frozen=True)
class Forget:
    """Drops the lookup of *name* answered on *reply*: its caller gave up."""

    name: str
    reply: ChanReply[Task | None]


# What the manager is told: by a spawn, by a service's run, by a lookup and
# by a removal
Message = Spawned | Started | Ready | Stopped | Finalizing | Current | Forget | Remove
