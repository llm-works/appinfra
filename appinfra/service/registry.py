# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The services the manager knows: by name and key, and who waits for whom."""

from __future__ import annotations

import itertools
import weakref

from ..runtime import Task
from .base import AsyncService, ScheduledService, Service
from .errors import CycleError
from .messages import Record
from .state import State


class Registry:
    """The record of every service taken in; used by the manager's task only."""

    def __init__(self) -> None:
        self._keys = itertools.count(1)
        self._names: dict[str, Record] = {}  # by name, until each has left
        self._live: dict[int, Record] = {}  # by key, until each has left
        # Every record something still holds: a live one, a caller's handle, a
        # live parent's list of children; what requests name a service by
        self._held: weakref.WeakValueDictionary[int, Record] = (
            weakref.WeakValueDictionary()
        )
        # A lost service's task: not taken in again while its thread runs
        self._lost: weakref.WeakKeyDictionary[Service, Task] = (
            weakref.WeakKeyDictionary()
        )
        self._waiting: dict[Record, None] = {}  # on dependencies, in order
        # By name: how many live services depend on it, children included
        self._dependents: dict[str, int] = {}

    def refusal(self, service: Service) -> Exception | None:
        """Why *service* may not be taken in; None if it may."""
        wrong_kind = _kind_refusal(service)
        if wrong_kind is not None:
            return wrong_kind
        if service.name in self._names:
            return ValueError(f"service '{service.name}' is running already")
        left_running = self._lost.get(service)
        if left_running is not None and left_running.alive():
            # Two runs of one object would share its token and its state
            return ValueError(f"service '{service.name}' was lost, and still runs")
        found = self._cycle(service)
        return None if found is None else CycleError(found)

    def add(self, service: Service, parent: Record | None) -> Record:
        """Take *service* in: a new record, waiting if a dependency does not run."""
        depends_on = tuple(service.depends_on)
        record = Record(next(self._keys), service, service.name, parent, depends_on)
        self._names[record.name] = self._live[record.key] = record
        self._held[record.key] = record
        for dep in record.depends_on:
            self._dependents[dep] = self._dependents.get(dep, 0) + 1
        record.waiting_on = self._first_missing(service)
        if record.waiting_on is not None:
            self._waiting[record] = None
        return record

    def remove(self, record: Record) -> None:
        """*record* has left: its name is free again."""
        del self._names[record.name], self._live[record.key]
        self._waiting.pop(record, None)
        for dep in record.depends_on:
            count = self._dependents[dep] - 1
            if count:
                self._dependents[dep] = count
            else:
                del self._dependents[dep]

    def has_dependents(self, record: Record) -> bool:
        """True while a live service depends on *record*'s name."""
        return record.name in self._dependents

    def lose(self, record: Record) -> None:
        """Remember that *record*'s service was left running on its thread."""
        if record.task is not None:
            self._lost[record.service] = record.task

    def live(self, key: int) -> Record | None:
        """The record of service *key*, unless it has left."""
        return self._live.get(key)

    def held(self, key: int) -> Record | None:
        """The record of service *key*, left or not, while something holds it."""
        return self._held.get(key)

    def records(self) -> list[Record]:
        """Every record that has not left."""
        return list(self._live.values())

    def waiting(self) -> list[Record]:
        """The records waiting for a dependency."""
        return list(self._waiting)

    def is_waiting(self, record: Record) -> bool:
        """True while *record* waits for a dependency."""
        return record in self._waiting

    def unwait(self, record: Record) -> None:
        """*record* waits no longer: it was stopped before it began."""
        self._waiting.pop(record, None)

    def released(self) -> list[Record]:
        """The waiting records whose dependencies now run; they wait no longer."""
        free = []
        for record in list(self._waiting):
            record.waiting_on = self._first_missing(record.service)
            if record.waiting_on is None:
                del self._waiting[record]
                free.append(record)
        return free

    def _first_missing(self, service: Service) -> str | None:
        """The first of *service*'s dependencies not RUNNING; None once all are."""
        for dep in service.depends_on:
            record = self._names.get(dep)
            if record is None or record.state != State.RUNNING:
                return dep
        return None

    def _cycle(self, service: Service) -> list[str] | None:
        """The names on a dependency cycle through *service*; None if there is none."""
        stack = [(dep, [service.name, dep]) for dep in service.depends_on]
        seen: set[str] = set()
        while stack:
            name, path = stack.pop()
            if name == service.name:
                return path[:-1]
            if name in seen or name not in self._names:
                continue
            seen.add(name)
            deps = self._names[name].service.depends_on
            stack.extend((dep, [*path, dep]) for dep in deps)
        return None


def _kind_refusal(service: object) -> TypeError | None:
    """Why *service* is no service that can run; None if it can."""
    if not isinstance(service, Service):
        return TypeError(f"{type(service).__name__} is not a Service")
    if isinstance(service, ScheduledService):
        if isinstance(service, AsyncService):
            return TypeError("a ScheduledService cannot be an AsyncService")
        if type(service).run is not ScheduledService.run:
            return TypeError("a ScheduledService implements tick(), not run()")
    return None
