# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: a gate in front of something that spawns, holding one of its *limit*
slots for each running task spawned through it."""

from __future__ import annotations

import collections
import functools
import threading
from collections.abc import Callable

from .core.gate import Admit, Gate
from .core.task import Spawner, Task
from .errors import PoolFullError
from .gated import Gated

# The fewest pending entries at which the ended ones are dropped
_COMPACT_MIN = 64

# A pending task, with what launches it
_Entry = tuple[Task, Callable[[], None]]


class Pool(Gated):
    """At most *limit* of the tasks spawned through it run at once. spawn()
    never waits: a task past the limit is pending, and launched in spawn
    order as a slot frees; with a *capacity*, at most so many are pending,
    and spawn() raises PoolFullError past them. The task is the spawner's,
    returned unchanged; it holds its slot until it has ended, however it ends,
    a lost one until its function returns. A pending task that is cancelled or
    killed ends without its call and without waiting for a slot.

    Example:
        pool = Pool(this_task(), limit=8)
        tasks = [pool.spawn(fetch, url) for url in urls]
        pages = [task.wait() for task in tasks]
    """

    def __init__(
        self, spawner: Spawner, limit: int, capacity: int | None = None
    ) -> None:
        """A pool of *limit* slots in front of *spawner*: a Runtime,
        this_task(), a Scheduler, another Pool or an After. *capacity* is the
        most tasks that may be pending: 0 for none, None for no bound.

        Raises:
            TypeError: If *limit* or *capacity* is not an int; a bool is none.
            ValueError: If *limit* is below 1, or *capacity* below 0.
        """
        _check_int("limit", limit, 1)
        if capacity is not None:
            _check_int("capacity", capacity, 0)
        super().__init__(spawner)
        self._capacity = capacity
        # The ids of the tasks that have one of the *capacity* places, from
        # their spawn until they start or end; empty without a capacity. Added
        # to under the lock; a task's end removes its own without it, as a
        # cancel may come from a finalizer, on a thread that has the lock
        self._placed: set[int] = set()
        # Guards everything below. Nothing is let go of under it, as what that
        # finalizes may use the pool
        self._lock = threading.Lock()
        self._free = limit  # slots free: none while a task is pending
        self._pending: collections.deque[_Entry] = collections.deque()  # spawn order
        # The length at which ended ones are dropped from _pending
        self._compact_at = _COMPACT_MIN
        # Those a slot came back to, until launched, and whether a thread does it
        self._starting: collections.deque[_Entry] = collections.deque()
        self._launching = False
        # The ids of those in _starting that have no slot any more: _reclaim()
        self._slotless: set[int] = set()
        self._full = f"the pool is full: limit={limit}, capacity={capacity}"

    def _admission(self) -> Admit | None:
        """Gated._admission(): with a capacity, a full pool refuses the spawn."""
        return None if self._capacity is None else self._admit

    def _admit(self, task_id: int) -> Gate:
        """Take a slot for the task *task_id*, else a place among the pending;
        PoolFullError if there is neither. Returns what then gates the task."""
        with self._lock:
            self._reclaim()
            now = self._free > 0
            if now:
                self._free -= 1
            has_place = now or self._take_place(task_id)
        if not has_place:
            raise PoolFullError(self._full)
        return self._run if now else functools.partial(self._gate, placed=True)

    def _take_place(self, task_id: int) -> bool:
        """Under the lock: take the task *task_id* a place among the pending;
        False if none is left."""
        if self._capacity is None:
            return True
        if len(self._placed) >= self._capacity:
            return False
        self._placed.add(task_id)
        return True

    def _gate(self, task: Task, go: Callable[[], None], placed: bool = False) -> None:
        """The pool's gate: *task* runs now if a slot is free, else once one
        is. Not *placed* by _admit(), it comes from a gate in front, and ends
        with PoolFullError if no place is left."""
        if task._t.stop.is_set():
            # Never launched, so it takes no slot: a pool in front may have
            # passed on the one it had there, to a task that needs this one
            self._placed.discard(task.id)
            go()
            return
        entry, dropped = (task, go), None
        with self._lock:
            if not placed:
                self._reclaim()
            now = self._free > 0  # for one placed: a slot came back since
            if now:
                self._free -= 1
                self._placed.discard(task.id)
            elif placed := placed or self._take_place(task.id):
                dropped = self._compact()
                self._pending.append(entry)
        del dropped
        if now:
            self._run(task, go)
        elif not placed:
            task._refuse(PoolFullError(self._full))
        elif self._capacity is not None:
            # Before its waits see the end: they find the place free
            task._when_ended(functools.partial(self._placed.discard, task.id))

    def _compact(self) -> collections.deque[_Entry] | None:
        """Under the lock: drop the pending tasks that have ended, as a cancel
        ends them, once there are enough; amortized O(1) per append. Returns
        what held them, to be let go of once the lock is released."""
        if len(self._pending) < self._compact_at:
            return None
        dropped = self._pending
        self._pending = collections.deque(e for e in dropped if e[0].alive())
        self._compact_at = max(_COMPACT_MIN, 2 * len(self._pending))
        return dropped

    def _run(self, task: Task, go: Callable[[], None]) -> None:
        """Launch *task*, which holds a slot. Not at its end: a lost task
        keeps its slot while its function runs."""
        task._when_returned(self._give_back)
        go()

    def _give_back(self) -> None:
        """A task's slot is free: launch the next pending task, or keep it.
        Never waits or raises; one thread does the launches, so a pending
        task that ends as it is launched does not recurse here."""
        with self._lock:
            # At once, also if another thread launches it: a pool in front
            # passes its own slot on next, and counts on this one
            ended = self._pass_on()
            if self._launching:
                return
            self._launching = True
        del ended
        while True:
            with self._lock:
                if not self._starting:
                    self._launching = False
                    return
                task, go = self._starting.popleft()
                has_slot = task.id not in self._slotless
                self._slotless.discard(task.id)
            if has_slot:
                self._run(task, go)
            else:
                go()  # stopped, so not launched
            del task, go  # before the lock is taken again

    def _pass_on(self) -> list[_Entry]:
        """Under the lock: give a slot that came back to the next pending
        task, or free it. Returns the ended ones it dropped, to be let go of
        once the lock is released."""
        ended: list[_Entry] = []
        while self._pending:
            entry = self._pending.popleft()
            if entry[0].alive():
                self._placed.discard(entry[0].id)
                self._starting.append(entry)
                return ended
            ended.append(entry)
        self._free += 1
        return ended

    def _reclaim(self) -> None:
        """Under the lock: if the pool is full, pass on the slots of the tasks
        that were stopped as they waited for the launch of others."""
        if self._capacity is None or self._free or len(self._placed) < self._capacity:
            return
        # A task whose stop is set is not launched any more. Its end does not
        # give the slot back itself: that takes the lock (see _placed)
        stopped = [
            task.id
            for task, _ in self._starting
            if task.id not in self._slotless and task._t.stop.is_set()
        ]
        self._slotless.update(stopped)
        for _ in stopped:
            ended = self._pass_on()
            # Kept, for the thread that launches to let go of
            self._slotless.update(task.id for task, _ in ended)
            self._starting.extend(ended)


def _check_int(name: str, value: object, least: int) -> None:
    """TypeError unless *value* is an int, and no bool; ValueError if it is
    below *least*."""
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, not {value!r}")
    if value < least:
        raise ValueError(f"{name} must be {least} or more, not {value}")
