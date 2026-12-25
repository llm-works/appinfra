# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Count what a runtime runs for units of one kind: ``python -m
tests.e2e.runtime.census <kind> <first> <more>`` prints, as one JSON line, a
snapshot of this process with none, *first*, *first* + *more* and again no
units running, and how many processes the units ran in. A kind that begins
with "worker-" runs on a Scheduler of one worker, whose process the snapshots
are of."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import gc
import itertools
import json
import os
import re
import sys
import threading
import time
import types
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any, Protocol

from appinfra.log import Logger
from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Spawner,
    Target,
    Task,
    TaskKind,
)
from appinfra.runtime.core.process import _ProcessTask
from appinfra.service import Config, Service, Services
from tests.e2e.runtime import jobs
from tests.helpers.lg import quiet_lg

# Seconds a unit may take to run, or to stop: the failure path
DUE = 60.0

# A task's own thread: appinfra-rt-<id>, with its name if it has one
_TASK_THREAD = re.compile(r"appinfra-rt-\d+(-.+)?")


def snapshot() -> dict[str, Any]:
    """The threads besides the main one, by name, the coroutines, by
    function, and the asyncio tasks alive in this process."""
    _starters_ended()
    gc.collect()
    found = gc.get_objects()
    coroutines = (o.cr_code.co_qualname for o in found if _is_coroutine(o))
    return {
        "threads": Counter(
            _thread_kind(t.name)
            for t in threading.enumerate()
            if t is not threading.main_thread()
        ),
        "coroutines": Counter(coroutines),
        "tasks": sum(isinstance(o, asyncio.Task) for o in found),
    }


# The starting threads of the process tasks launched so far. Each ends on its
# own once it has handed its child to rt-io, which nothing signals, and may
# still run after the child's units report
_STARTERS: list[threading.Thread] = []


@contextlib.contextmanager
def _recording_starters() -> Iterator[None]:
    """Record each process task's starting thread as the task is launched."""
    launch = _ProcessTask.launch

    def recorded(task: _ProcessTask) -> None:
        launch(task)
        starter = task._starter
        assert starter is not None  # launch() has just made it
        _STARTERS.append(starter)

    _ProcessTask.launch = recorded  # type: ignore[method-assign]
    try:
        yield
    finally:
        _ProcessTask.launch = launch  # type: ignore[method-assign]


def _starters_ended() -> None:
    """Wait for every recorded starting thread to end; TimeoutError past DUE."""
    deadline = time.monotonic() + DUE
    for thread in _STARTERS:
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            raise TimeoutError(f"a process task's starting thread ran past {DUE} s")


def _is_coroutine(found: object) -> bool:
    return isinstance(found, types.CoroutineType)


def _thread_kind(name: str) -> str:
    """*name* without a task's id: "task", or "task-<name>" for a named one."""
    match = _TASK_THREAD.fullmatch(name)
    return name if match is None else "task" + (match[1] or "")


class Units(Protocol):
    """Units of one kind, in a runtime."""

    def add(self, count: int) -> set[int]:
        """Run *count* more; once all do, the processes they report from."""

    def stop(self) -> None:
        """Stop every unit, and wait for each to end."""


class TaskUnits:
    """Tasks of one job, spawned on a spawner."""

    def __init__(
        self, spawner: Spawner, job: Callable[[Chan[int]], Any], target: Target
    ) -> None:
        self._spawner, self._job, self._target = spawner, job, target
        self._tasks: list[Task] = []

    def add(self, count: int) -> set[int]:
        up: Chan[int] = Chan(None)
        for _ in range(count):
            self._tasks.append(self._spawner.spawn(self._job, up, target=self._target))
        return {up.recv(timeout=DUE) for _ in range(count)}

    def stop(self) -> None:
        _stop(self._tasks)


class ServiceUnits:
    """Idle services of one kind, run on *target*; their Services' manager is in
    the caller's process."""

    def __init__(
        self,
        rt: Runtime,
        lg: Logger,
        make: Callable[[Logger, str], Service],
        target: Target,
    ) -> None:
        config = Config(target=target)
        self._services, self._lg, self._make = Services.start(rt, config), lg, make
        self._names = (f"svc-{i}" for i in itertools.count())
        self._tasks: list[Task] = []

    def add(self, count: int) -> set[int]:
        added = [
            self._services.spawn(self._make(self._lg, next(self._names)))
            for _ in range(count)
        ]
        for task in added:
            task.wait_ready(DUE)
        self._tasks += added
        return set()  # a service reports no process

    def stop(self) -> None:
        _stop(self._tasks)


def _stop(tasks: list[Task]) -> None:
    """Stop *tasks* and wait for each to end; none is kept."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        if not task.join(DUE):
            raise TimeoutError(f"a unit did not stop in {DUE} s")
    tasks.clear()


def _workers(rt: Runtime) -> Scheduler:
    """A Scheduler of at most two worker processes."""
    return Scheduler(rt, SchedulerPolicy(max_workers=2), kind=TaskKind.PROCESS)


# What a kind begins with whose units run in, and are counted in, one worker
_IN_WORKER = "worker-"

# More slots of each kind than units, and the snapshot's own job: the worker
# starts this many runners for async jobs, and then adds none
_WORKER_SLOTS = 256


def _one_worker(rt: Runtime) -> Scheduler:
    """The runtime's spawner: a Scheduler of one worker process."""
    policy = SchedulerPolicy(
        max_workers=1, sync_slots=_WORKER_SLOTS, async_slots=_WORKER_SLOTS
    )
    return Scheduler(rt, policy, kind=TaskKind.PROCESS)


async def _counted() -> dict[str, Any]:
    """snapshot() of the worker this runs in, this job in it."""
    return snapshot()


def _worker_snapshot(rt: Runtime) -> dict[str, Any]:
    """snapshot() of the one worker of *rt*'s spawner."""
    found: dict[str, Any] = rt.spawn(_counted, target=Target.SCHED).wait(DUE)
    return found


_JOBS: dict[str, Callable[[Chan[int]], Any]] = {
    "async-task": jobs.parked_async,
    "sync-task": jobs.parked_sync,
    "async-call": jobs.in_async_call,
    "plain-call": jobs.in_plain_call,
    "held-call": jobs.in_held_call,
    "held-task": jobs.held_parked,
    "uninterrupted-call": jobs.in_uninterrupted_call,
}
_SERVICES: dict[str, Callable[[Logger, str], Service]] = {
    "async-service": jobs.Logging,
    "sync-service": jobs.LoggingSync,
}


def _units(kind: str, rt: Runtime, lg: Logger) -> Units:
    """The units of *kind*, none running yet."""
    unit = kind.removeprefix(_IN_WORKER)
    target = Target.LOCAL if unit == kind else Target.SCHED
    if unit in _JOBS:
        return TaskUnits(rt, _JOBS[unit], target)
    if unit in _SERVICES:
        return ServiceUnits(rt, lg, _SERVICES[unit], target)
    if kind == "isolated":
        return TaskUnits(rt, jobs.parked_sync, Target.ISOLATED)
    if kind == "scheduled":
        return TaskUnits(_workers(rt), jobs.parked_async, Target.SCHED)
    raise SystemExit(f"no such kind: {kind}")


# The kinds whose units park on this process's event loop
_ON_LOOP = frozenset(
    {
        "async-task",
        "async-call",
        "plain-call",
        "held-call",
        "held-task",
        "uninterrupted-call",
        "async-service",
        "sync-service",
    }
)


async def _settled() -> None:
    """Runs once every unit that ran before it has parked: the loop takes
    its tasks' steps in turn."""


def census(kind: str, first: int, more: int) -> dict[str, Any]:
    """Snapshots with no, *first*, *first* + *more* and no units of *kind*
    again, and the processes the units ran in at each size."""
    lg = quiet_lg()
    in_worker = kind.startswith(_IN_WORKER)
    spawner = _one_worker if in_worker else None
    with _recording_starters(), Runtime(lg, spawner=spawner) as rt:
        taken = functools.partial(_worker_snapshot, rt) if in_worker else snapshot
        units = _units(kind, rt, lg)
        snapshots, pids, children = [taken()], {os.getpid()}, []
        for count in (first, more):
            pids |= units.add(count)
            children.append(len(pids) - 1)
            if kind in _ON_LOOP:
                rt.spawn(_settled).wait(DUE)
            snapshots.append(taken())
        units.stop()
        snapshots.append(taken())
    return {"snapshots": snapshots, "children": children}


if __name__ == "__main__":
    print(json.dumps(census(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))))
