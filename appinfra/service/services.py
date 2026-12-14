# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a set of services, and the task that manages them."""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass
from typing import cast

from ..log import Logger
from ..runtime import (
    Chan,
    Scope,
    Spawner,
    StoppedError,
    Target,
    Task,
    TaskDone,
    this_task,
)
from .base import Service
from .config import Config
from .errors import DuplicateServiceError, NotReadyError, StartTimeoutError
from .task import ServiceTask, spawn


class Services(Task):
    """A set of services, and the task that manages them: names are unique, and
    a service not ready within the start timeout is stopped. cancel() stops
    every service, then wait() returns once they have ended.

    Example:
        services = Services.start(rt, Config())
        services.spawn(Api(lg)).wait_ready(10.0)
        services.cancel().join()
    """

    # Set on the handle as it is started
    _inbox: Chan[_Spawned | TaskDone]
    _services: Scope[ServiceTask]
    _target: Target

    @classmethod
    def start(cls, spawner: Spawner, config: Config) -> Services:
        """Start the manager task on *spawner*, a Runtime as a rule."""
        inbox: Chan[_Spawned | TaskDone] = Chan(None)
        services = Scope(spawner, task_type=ServiceTask, timeout=config.stop_timeout)
        manager = Scope(spawner, task_type=cls).spawn(
            _manage, inbox, services, config, name="services", target=Target.LOCAL
        )
        manager._inbox, manager._services = inbox, services
        manager._target = config.target
        return manager

    def spawn(self, service: Service) -> ServiceTask:
        """Spawn *service*'s task; it is returned at once, before it is ready.

        Raises:
            RuntimeError: Once the Services is stopping.
        """
        # The runtime only sends a TaskDone there, which the inbox takes
        done = cast("Chan[TaskDone]", self._inbox)
        task = spawn(self._services, service, self._target, done)
        self._inbox.send(_Spawned(task, time.monotonic()))
        return task


@dataclass(frozen=True)
class _Spawned:
    """A service's task was spawned, at *at* (monotonic seconds)."""

    task: ServiceTask
    at: float


def _manage(
    inbox: Chan[_Spawned | TaskDone], services: Scope[ServiceTask], config: Config
) -> None:
    """The manager: take spawns and ends until stopped, then stop the services."""
    me = this_task()
    book = _Book(me.lg, config.start_timeout)
    try:
        while True:
            now = time.monotonic()
            book.expire(now)
            due = book.next_due()
            timeout = None if due is None else max(0.0, due - now)
            try:
                event = inbox.recv(timeout=timeout, stop=me.stop)
            except TimeoutError:
                continue
            if isinstance(event, TaskDone):
                book.ended(event.task_id)
            else:
                book.spawned(event.task, event.at)
    except StoppedError:
        pass  # its stop: the services stop, and its wait() returns
    finally:
        services.close()


class _Book:
    """What spans services: their names, and their start deadlines."""

    def __init__(self, lg: Logger, start_timeout: float) -> None:
        self._lg = lg
        self._start_timeout = start_timeout
        self._by_id: dict[int, ServiceTask] = {}
        self._by_name: dict[str, ServiceTask] = {}
        self._due: list[tuple[float, int]] = []  # a heap: (deadline, task id)
        self._ended: set[int] = set()  # ended before their spawn was taken

    def spawned(self, task: ServiceTask, at: float) -> None:
        """Take in *task*, spawned at *at*; a duplicate name stops it."""
        if task.id in self._ended:
            self._ended.discard(task.id)
            task._readiness_of().fail(NotReadyError(_name(task)))
            return
        self._by_id[task.id] = task
        name = _name(task)
        holder = self._by_name.get(name)
        # One ended whose end is yet to come here frees the name: a caller
        # that saw it end may spawn its successor at once
        if holder is not None and holder.alive():
            self._stop(task, DuplicateServiceError(name), "duplicate service name")
            return
        self._by_name[name] = task
        heapq.heappush(self._due, (at + self._start_timeout, task.id))

    def ended(self, task_id: int) -> None:
        """The task *task_id* has ended: its name is free."""
        task = self._by_id.pop(task_id, None)
        if task is None:
            self._ended.add(task_id)  # its spawn is yet to be taken
            return
        if self._by_name.get(_name(task)) is task:
            del self._by_name[_name(task)]
        task._readiness_of().fail(NotReadyError(_name(task)))  # its worker died, say

    def expire(self, now: float) -> None:
        """Stop each service not ready by its deadline, past at *now*."""
        while self._due and self._due[0][0] <= now:
            _, task_id = heapq.heappop(self._due)
            task = self._by_id.get(task_id)
            if task is not None:
                why = StartTimeoutError(_name(task), self._start_timeout)
                self._stop(task, why, "service not ready in time")

    def next_due(self) -> float | None:
        """The earliest start deadline still pending, if any."""
        return self._due[0][0] if self._due else None

    def _stop(self, task: ServiceTask, why: Exception, message: str) -> None:
        """Fail *task*'s readiness with *why* and cancel it, unless it was
        ready, or failed, first."""
        readiness = task._readiness_of()
        readiness.fail(why)
        try:
            readiness.wait(0)
        except BaseException as e:
            if e is why:
                self._lg.warning(message, extra={"service": _name(task)})
                task.cancel()


def _name(task: ServiceTask) -> str:
    """The name of *task*'s service: its task's name."""
    assert task.name is not None, "a service's task is named after it"
    return task.name
