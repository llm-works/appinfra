# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's decisions: which lane a task takes, which worker it goes to,
when workers start and when they retire. Each reads a Load, a snapshot of the
queues and the workers; subclass Policy to change any of them."""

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
    """The queue a task waits in, and the kind of slot it takes in a worker."""

    SYNC = "sync"  # a plain function: holds a thread, and a core while it computes
    ASYNC = "async"  # a coroutine function: yields while it waits


def sync_lane(fn: F) -> F:
    """Mark the async function *fn* as sync work: its task holds one thread
    for its sync calls while it runs, and on a Scheduler takes the sync lane,
    holding a sync slot for its whole run.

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
    ready: bool  # its process has started and takes tasks
    slots: Mapping[Lane, int]  # tasks it runs at once, per lane
    # Tasks that hold a slot now, per lane: each it runs, but for one that waits
    # for a task it spawned, or one in a Scope it made. More than *slots* when
    # such a wait has just ended
    running: Mapping[Lane, int]
    # Tasks that wait so, their slots given back, per lane. In the load place()
    # is given for a task that may not take a slot given back, *running* is at
    # least the tasks of that kind, these included
    waiting: Mapping[Lane, int]
    # When it last ran no task; None while it runs one, or has one that waits
    idle_since: float | None
    # Started for one spawn(target=Target.ISOLATED) task, which alone runs on it: outside
    # max_workers, never placed on, retired as its task ends
    dedicated: bool = False

    def free(self, lane: Lane) -> int:
        """Free *lane* slots now: 0 until ready, and always 0 if dedicated."""
        if not self.ready or self.dedicated:
            return 0
        return max(0, self.slots[lane] - self.running[lane])

    @property
    def busy(self) -> int:
        """Tasks that hold a slot now, every lane together."""
        return sum(self.running.values())


@dataclass(frozen=True)
class Load:
    """The scheduler at one moment: the tasks waiting, per lane, and the live
    workers, ready or starting; retiring workers are left out."""

    now: float  # time.monotonic()
    queued: Mapping[Lane, int]
    workers: tuple[WorkerLoad, ...]
    # Shared workers killed in a row for their ready deadline: 0 again once
    # one gets ready. While it is not, a worker starting may hang too
    late: int

    @property
    def starting(self) -> int:
        """Workers started whose process is not ready yet."""
        return sum(1 for w in self.workers if not w.ready)

    @property
    def shared(self) -> tuple[WorkerLoad, ...]:
        """The workers tasks are placed on: every one but the dedicated."""
        return tuple(w for w in self.workers if not w.dedicated)


def _before(lane: Lane, other: Lane) -> bool:
    """True if *lane* comes before *other* in Lane's order."""
    order = list(Lane)
    return order.index(lane) < order.index(other)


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
    *max_workers* run; past that, tasks share, the least busy worker with a
    free slot first. *min_workers* always run; a worker idle for
    *idle_timeout* seconds beyond those retires; one not ready within
    *ready_timeout* seconds is killed; while no shared worker is ready, as one
    that ended before it was ready.
    Either timeout may be ``float("inf")``: never.
    A sync task takes one of *sync_slots* per worker, an async task one of
    *async_slots*.
    The counts are of the shared workers: a spawn(target=Target.ISOLATED)
    task's worker is outside them. The methods must answer at once, without blocking.
    """

    max_workers: int = field(default_factory=_cores_but_one)
    min_workers: int = 0
    sync_slots: int = 1
    async_slots: int = 100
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
        if self.sync_slots < 1 or self.async_slots < 1:
            raise ValueError("a worker has 1 slot or more per lane")
        # Negated, so that NaN fails them too
        if not self.idle_timeout >= 0:
            raise ValueError(f"idle_timeout must not be negative: {self.idle_timeout}")
        if not self.ready_timeout > 0:
            raise ValueError(f"ready_timeout must be positive: {self.ready_timeout}")

    def _check_types(self) -> None:
        """Raise TypeError for a count that is not an int, or a timeout that is
        not a number; a bool is neither."""
        # A float count passes the value checks and fails range() at dispatch
        for name in ("max_workers", "min_workers", "sync_slots", "async_slots"):
            value = getattr(self, name)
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

    def slots(self) -> dict[Lane, int]:
        """The slots each worker started from now on has, per lane."""
        return {Lane.SYNC: self.sync_slots, Lane.ASYNC: self.async_slots}

    def place(self, lane: Lane, load: Load) -> int | None:
        """The id of the worker the first task waiting in *lane* goes to, which
        must have a free *lane* slot; None keeps the task waiting."""
        free = [w for w in load.shared if w.free(lane) > 0]
        if not free:
            return None
        best = min(free, key=lambda w: (w.busy, sum(w.waiting.values()), w.id))
        if best.busy and self._starting_for(lane, load):
            return None  # not beside a running task: a worker is coming up for it
        return best.id

    def start(self, load: Load) -> int:
        """How many workers to start now: one for each task waiting that no
        idle or starting worker will take."""
        shared = load.shared
        live = len(shared)
        spare = sum(1 for w in shared if not w.busy and not any(w.waiting.values()))
        need = sum(load.queued.values()) - spare
        return max(self.min_workers - live, min(self.max_workers - live, need), 0)

    def _starting_for(self, lane: Lane, load: Load) -> bool:
        """True if a worker starting now is left for the first task waiting
        in *lane*, once the tasks of the lanes placed before it have theirs."""
        if load.late:
            return False  # starts hang: no task waits for one
        starting = sum(1 for w in load.shared if not w.ready)
        # The dispatcher places the lanes in Lane's order: the sync one first
        ahead = sum(load.queued[each] for each in Lane if _before(each, lane))
        return starting > ahead

    def retire(self, load: Load) -> list[int]:
        """The ids of the workers to retire now; dedicated ones are ignored."""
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
