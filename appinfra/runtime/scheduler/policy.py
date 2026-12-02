# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Scheduler decides, apart from how it carries it out: which lane a job
takes, which worker it goes to, when workers start and when they retire. Each
decision reads a Load, a snapshot of the queues and the workers, and returns
an answer; subclass Policy to change any of them."""

from __future__ import annotations

import enum
import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..core.args import _async_callable


class Lane(enum.Enum):
    """The queue a job waits in, and the kind of slot it takes in a worker."""

    SYNC = "sync"  # a plain function: holds a thread, and a core while it computes
    ASYNC = "async"  # a coroutine function: yields while it waits


@dataclass(frozen=True)
class WorkerLoad:
    """One worker process, as a Load shows it."""

    id: int
    ready: bool  # its process has started and takes jobs
    slots: Mapping[Lane, int]  # jobs it runs at once, per lane
    running: Mapping[Lane, int]  # jobs it runs now, per lane
    idle_since: float | None  # when it last ran no job; None while it runs one
    # Started for one spawn(process=True) job, which alone runs on it: outside
    # max_workers, never placed on, retired as its job ends
    dedicated: bool = False

    def free(self, lane: Lane) -> int:
        """Slots of *lane* it can take a job in now: none until it is ready,
        and none ever on a dedicated worker."""
        if not self.ready or self.dedicated:
            return 0
        return self.slots[lane] - self.running[lane]

    @property
    def busy(self) -> int:
        """Jobs it runs now, every lane together."""
        return sum(self.running.values())


@dataclass(frozen=True)
class Load:
    """The scheduler at one moment: the jobs waiting for a slot, per lane, and
    the live workers, ready or starting. A retiring worker is not among them."""

    now: float  # time.monotonic()
    queued: Mapping[Lane, int]
    workers: tuple[WorkerLoad, ...]

    @property
    def starting(self) -> int:
        """Workers started whose process is not ready yet."""
        return sum(1 for w in self.workers if not w.ready)

    @property
    def shared(self) -> tuple[WorkerLoad, ...]:
        """The workers jobs are placed on: every one but the dedicated."""
        return tuple(w for w in self.workers if not w.dedicated)


def _cores_but_one() -> int:
    """Every core this process may run on but one, which the scheduling
    process keeps: its CPU affinity where the platform has one (Linux; a
    cpuset or taskset limits it), else every core of the machine."""
    if hasattr(os, "sched_getaffinity"):
        cores = len(os.sched_getaffinity(0))
    else:
        cores = os.cpu_count() or 2
    return max(1, cores - 1)


@dataclass(frozen=True)
class Policy:
    """The default decisions: jobs go to the least busy worker with a free
    slot; a worker starts for each job no slot takes, up to *max_workers*;
    *min_workers* always run; a worker idle for *idle_timeout* seconds beyond
    those retires, the newest first. A sync job takes one of *sync_slots* per
    worker, an async job one of *async_slots*. The counts are of the shared
    workers (Load.shared): a spawn(process=True) job's worker is its own,
    started and retired by the scheduler, outside them.

    The Scheduler calls these methods on its runtime's event loop thread, but
    lane() on the thread that spawns: each answers from its arguments at once,
    without blocking.

    Raises:
        ValueError: If a count or the timeout is out of range.
    """

    max_workers: int = field(default_factory=_cores_but_one)
    min_workers: int = 1
    sync_slots: int = 1
    async_slots: int = 100
    idle_timeout: float = 30.0

    def __post_init__(self) -> None:
        if self.max_workers < 1:
            raise ValueError(f"max_workers must be 1 or more, not {self.max_workers}")
        if not 0 <= self.min_workers <= self.max_workers:
            raise ValueError(
                f"min_workers must be 0 to max_workers ({self.max_workers}), "
                f"not {self.min_workers}"
            )
        if self.sync_slots < 1 or self.async_slots < 1:
            raise ValueError("a worker has 1 slot or more per lane")
        if self.idle_timeout < 0:
            raise ValueError(f"idle_timeout must not be negative: {self.idle_timeout}")

    def lane(self, fn: Callable[..., Any]) -> Lane:
        """The lane a job calling *fn* takes: async for a coroutine function."""
        return Lane.ASYNC if _async_callable(fn) else Lane.SYNC

    def slots(self) -> dict[Lane, int]:
        """The slots each worker started from now on has, per lane."""
        return {Lane.SYNC: self.sync_slots, Lane.ASYNC: self.async_slots}

    def place(self, lane: Lane, load: Load) -> int | None:
        """The worker the first job waiting in *lane* goes to: the least busy
        ready one with a free slot, the oldest of equals; None keeps it
        waiting. Asked while it returns a worker and jobs wait."""
        free = [w for w in load.workers if w.free(lane) > 0]
        if not free:
            return None
        return min(free, key=lambda w: (w.busy, w.id)).id

    def start(self, load: Load) -> int:
        """How many workers to start now: up to *min_workers*, then one for
        each job waiting that no slot will take, counting the slots of the
        workers starting, up to *max_workers*."""
        shared = load.shared
        live = len(shared)
        if live < self.min_workers:
            return self.min_workers - live
        starting = sum(1 for w in shared if not w.ready)
        need = 0
        for lane, slots in self.slots().items():
            waiting = load.queued[lane] - starting * slots
            need = max(need, math.ceil(waiting / slots))
        return max(0, min(self.max_workers - live, need))

    def retire(self, load: Load) -> list[int]:
        """The workers to retire now: idle for *idle_timeout* seconds, beyond
        *min_workers*, the newest first, so the oldest keep running."""
        shared = load.shared
        extra = len(shared) - self.min_workers
        idle = [w for w in shared if self._expired(w, load.now)]
        idle.sort(key=lambda w: w.id, reverse=True)
        return [w.id for w in idle[: max(0, extra)]]

    def next_check(self, load: Load) -> float | None:
        """Seconds until retire() may answer otherwise with no job coming or
        ending: the soonest an idle worker beyond *min_workers* times out;
        None while none could."""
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
