# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's decisions: which lane a task takes, which worker it goes to,
when workers start and when they retire. Each reads a Load, a snapshot of the
workers; subclass Policy to change any of them."""

from __future__ import annotations

import enum
import inspect
import os
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from ..core.callables import (
    _SYNC_LANE,
    _async_callable,
    _described,
    _mark,
    _on_sync_lane,
)

F = TypeVar("F", bound=Callable[..., Coroutine[Any, Any, Any]])


class Lane(enum.Enum):
    """What a task runs as in its worker, and which limit it counts toward."""

    SYNC = "sync"  # a plain function: holds a thread, and a core while it computes
    ASYNC = "async"  # a coroutine function: yields while it waits


# The field of a Policy that limits each lane's tasks in one worker
_LIMITS = {Lane.SYNC: "max_threads", Lane.ASYNC: "max_coroutines"}


def sync_lane(fn: F) -> F:
    """Mark the async function *fn* as sync work: its task holds one thread
    for its sync calls while it runs, and on a Scheduler takes the sync lane,
    counting toward max_threads for its whole run.

    For an async function that does its work in sync calls, through
    ``this_task().call()``. *fn* is returned as it is; a callable made from it
    is not marked.
    """
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(
            f"@sync_lane is for an async function, not {_described(fn)}: "
            "any other takes the sync lane already"
        )
    _mark(fn, _SYNC_LANE)
    return fn


@dataclass(frozen=True)
class WorkerLoad:
    """One worker process, as a Load shows it."""

    id: int
    ready: bool  # its process has started and runs tasks
    # The tasks it has, per lane: those it gets once it is ready included
    running: Mapping[Lane, int]
    idle_since: float | None  # when it last had no task; None while it has one
    # Started for one spawn(target=Target.ISOLATED) task, which alone runs on it: outside
    # max_workers, never placed on, retired as its task ends
    dedicated: bool = False

    @property
    def busy(self) -> int:
        """The tasks it has, every lane together."""
        return sum(self.running.values())


@dataclass(frozen=True)
class Load:
    """The scheduler at one moment: its live workers, ready or starting;
    retiring workers, and one killed as not ready in time, are left out."""

    now: float  # time.monotonic()
    workers: tuple[WorkerLoad, ...]

    @property
    def starting(self) -> int:
        """Workers started whose process is not ready yet."""
        return sum(1 for w in self.workers if not w.ready)

    @property
    def shared(self) -> tuple[WorkerLoad, ...]:
        """The workers tasks are placed on: every one but the dedicated."""
        return tuple(w for w in self.workers if not w.dedicated)


def _cores_but_one() -> int:
    """The cores this process may run on, less one; at least 1."""
    if hasattr(os, "sched_getaffinity"):
        cores = len(os.sched_getaffinity(0))
    else:
        cores = os.cpu_count() or 2
    return max(1, cores - 1)


@dataclass(frozen=True)
class Policy:
    """The default decisions; subclass to change any.

    Each task, sync or async, gets a worker of its own while fewer than
    *max_workers* run; past that, tasks share, the least busy worker with
    room first. A worker has at most *max_threads* sync tasks and
    *max_coroutines* async ones at once, None being no limit.
    *min_workers* always run; a worker idle for *idle_timeout* seconds beyond
    those retires; one not ready within *ready_timeout* seconds is killed;
    while no shared worker is ready, as one that ended before it was ready.
    Either timeout may be ``float("inf")``: never.
    The counts are of the shared workers: a spawn(target=Target.ISOLATED)
    task's worker is outside them. The methods must answer at once, without blocking.
    """

    max_workers: int = field(default_factory=_cores_but_one)
    min_workers: int = 0
    max_threads: int | None = None
    max_coroutines: int | None = None
    idle_timeout: float = 30.0
    ready_timeout: float = 60.0  # for a worker that hangs, not heavy imports

    def __post_init__(self) -> None:
        self._check_types()
        if self.max_workers < 1:
            raise ValueError(f"max_workers must be 1 or more, not {self.max_workers}")
        if not 0 <= self.min_workers <= self.max_workers:
            raise ValueError(
                f"min_workers must be 0 to max_workers ({self.max_workers}), "
                f"not {self.min_workers}"
            )
        for lane in Lane:
            limit = self._limit(lane)
            if limit is not None and limit < 1:
                raise ValueError(f"{_LIMITS[lane]} must be 1 or more, not {limit}")
        # Negated, so that NaN fails them too
        if not self.idle_timeout >= 0:
            raise ValueError(f"idle_timeout must not be negative: {self.idle_timeout}")
        if not self.ready_timeout > 0:
            raise ValueError(f"ready_timeout must be positive: {self.ready_timeout}")

    def _check_types(self) -> None:
        """Raise TypeError for a count that is not an int, or a timeout that is
        not a number; a bool is neither."""
        # A float count passes the value checks and fails range() at dispatch
        for name in ("max_workers", "min_workers", *_LIMITS.values()):
            value = getattr(self, name)
            if value is None and name in _LIMITS.values():
                continue  # no limit
            if type(value) is not int:
                raise TypeError(f"{name} must be an int, not {value!r}")
        for name in ("idle_timeout", "ready_timeout"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError(f"{name} must be seconds, not {value!r}")

    def lane(self, fn: Callable[..., Any]) -> Lane:
        """The lane a task calling *fn* takes: async for a coroutine function,
        unless marked @sync_lane. An override honours the mark by returning
        super().lane(fn) for an async function."""
        if _async_callable(fn) and not _on_sync_lane(fn):
            return Lane.ASYNC
        return Lane.SYNC

    def _limit(self, lane: Lane) -> int | None:
        """The most *lane* tasks a worker has at once; None is no limit."""
        return self.max_threads if lane is Lane.SYNC else self.max_coroutines

    def has_room(self, w: WorkerLoad, lane: Lane) -> bool:
        """Whether *w* may be given one more *lane* task."""
        limit = self._limit(lane)
        return limit is None or w.running[lane] < limit

    def place(self, lane: Lane, load: Load) -> int | None:
        """The id of the worker a new *lane* task goes to, one of *load.shared*
        with room for it, ready or starting; None starts a new one for it, or
        with *max_workers* running, ends it with SchedulerFullError."""
        room = [w for w in load.shared if self.has_room(w, lane)]
        best = min(room, key=lambda w: (w.busy, not w.ready, w.id), default=None)
        if best is None or best.busy and len(load.shared) < self.max_workers:
            return None
        return best.id

    def start(self, load: Load) -> int:
        """How many workers to start now, besides those place() starts."""
        return max(0, self.min_workers - len(load.shared))

    def retire(self, load: Load) -> list[int]:
        """The ids of the workers to retire now; ignored for a dedicated one,
        and for one still starting that has tasks."""
        shared = load.shared
        extra = len(shared) - self.min_workers
        idle = [w for w in shared if self._expired(w, load.now)]
        idle.sort(key=lambda w: w.id, reverse=True)
        return [w.id for w in idle[: max(0, extra)]]

    def next_check(self, load: Load) -> float | None:
        """Seconds until retire() may answer otherwise with no task coming or
        ending; None while it could not."""
        shared = load.shared
        if len(shared) <= self.min_workers:
            return None
        ends = [
            w.idle_since + self.idle_timeout - load.now
            for w in shared
            if w.ready and w.idle_since is not None
        ]
        return max(0.0, min(ends)) if ends else None

    def _expired(self, w: WorkerLoad, now: float) -> bool:
        """True if *w* has been idle for *idle_timeout* seconds."""
        if not w.ready or w.idle_since is None:
            return False
        return now - w.idle_since >= self.idle_timeout


# A Scheduler's policy unless given one: frozen, so every scheduler can share it
DEFAULT_POLICY = Policy()
