# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The services the manager knows: by name and key, and who waits for whom."""

from __future__ import annotations

import graphlib
import inspect
import itertools
from dataclasses import dataclass

from ..runtime import Promise, Task, is_uninterrupted
from .base import AsyncService, ScheduledService, Service
from .errors import CycleError
from .facts import Facts, new_facts, state_of
from .state import State, Verdict


@dataclass(eq=False, slots=True)  # one per service: no dict
class Record:
    """A service as the manager keeps it, and nothing else reads: what is
    fixed as it is taken in, its facts, and what the manager acts on it by.
    Nothing here says how far it is: its facts do."""

    key: int
    service: Service
    name: str
    facts: Facts  # what has happened to it: what its state is worked out from
    parent: Record | None = None  # the service whose run spawned it
    depends_on: tuple[str, ...] = ()  # its service's, as it was taken in
    task: Task | None = None  # its task, once the manager spawned it
    # What the task of a child taken in before its dependencies run waits on:
    # settled once they do, failed if it is stopped first
    go: Promise[None] | None = None
    ended: Verdict | None = None  # what it leaves with, once its children have left
    check_logged: bool = False  # its health check failed, and that is logged


class Registry:
    """The record of every service taken in; used by the manager's task only."""

    def __init__(self) -> None:
        self._keys = itertools.count(1)
        self._names: dict[str, Record] = {}  # by name, until each has left
        self._live: dict[int, Record] = {}  # by key, until each has left
        self._waiting: dict[Record, None] = {}  # on dependencies, in order
        # Each parent's live children: absent for a service with none
        self._children: dict[Record, dict[Record, None]] = {}

    def refusal(self, service: Service) -> Exception | None:
        """Why *service* may not be taken in; None if it may."""
        wrong_kind = _kind_refusal(service)
        if wrong_kind is not None:
            return wrong_kind
        if service.name in self._names:
            return ValueError(f"service '{service.name}' is running already")
        found = self._cycle(service)
        return None if found is None else CycleError(found)

    def add(self, service: Service, parent: Record | None) -> Record:
        """Take *service* in: a new record, waiting if a dependency does not run."""
        key, name = next(self._keys), service.name
        depends_on = tuple(service.depends_on)
        record = Record(key, service, name, new_facts(key, name), parent, depends_on)
        self._names[record.name] = self._live[record.key] = record
        if self._first_missing(record) is not None:
            self._waiting[record] = None
        if parent is not None:
            self._children.setdefault(parent, {})[record] = None
        return record

    def remove(self, record: Record) -> None:
        """*record* has left: its name is free again."""
        del self._names[record.name], self._live[record.key]
        self._waiting.pop(record, None)
        parent = record.parent
        siblings = None if parent is None else self._children.get(parent)
        if parent is not None and siblings is not None:
            siblings.pop(record, None)
            if not siblings:
                del self._children[parent]

    def tree(self, record: Record) -> list[Record]:
        """*record* and every service below it that has not left, each after
        the one whose run spawned it."""
        tree = [record]
        for each in tree:  # which grows as it goes: a tree may be deep
            tree.extend(self._children.get(each, ()))
        return tree

    def has_children(self, record: Record) -> bool:
        """True while a service *record*'s run spawned has not left."""
        return record in self._children

    def waits(self, record: Record) -> bool:
        """True while *record* waits for a dependency to run."""
        return record in self._waiting

    def waiting_on(self, record: Record) -> str | None:
        """The dependency *record* waits for; None if it waits for none."""
        return self._first_missing(record) if record in self._waiting else None

    def stop_order(self) -> graphlib.TopologicalSorter[Record]:
        """The live services no run spawned, in the order to stop them: each
        after those that depend on it. A service stands for its children too,
        which stop with it."""
        users = self._users()
        while True:
            order = graphlib.TopologicalSorter(users)
            try:
                order.prepare()
                return order
            except graphlib.CycleError as e:
                # Two trees, each with a child that depends on the other: no
                # order fits both, so one of the two is stopped regardless
                user, used = e.args[1][:2]
                users[used].discard(user)

    def _users(self) -> dict[Record, set[Record]]:
        """Each live root, and the live roots that depend on its tree."""
        live = self._live.values()
        roots = {record: _root(record) for record in live}
        users: dict[Record, set[Record]] = {r: set() for r in live if r.parent is None}
        for record, root in roots.items():
            for dep in record.depends_on:
                used = self._names.get(dep)
                if used is not None:
                    users[roots[used]].add(root)
        for root in users:
            users[root].discard(root)  # what it and its children need of each other
        return users

    def live(self, key: int) -> Record | None:
        """The record of service *key*, unless it has left."""
        return self._live.get(key)

    def records(self) -> list[Record]:
        """Every record that has not left."""
        return list(self._live.values())

    def waiting(self) -> list[Record]:
        """The records waiting for a dependency."""
        return list(self._waiting)

    def unwait(self, record: Record) -> None:
        """*record* waits no longer: it was stopped before it began."""
        self._waiting.pop(record, None)

    def released(self) -> list[Record]:
        """The waiting records whose dependencies now run; they wait no longer."""
        free = []
        for record in list(self._waiting):
            if self._first_missing(record) is None:
                del self._waiting[record]
                free.append(record)
        return free

    def _first_missing(self, record: Record) -> str | None:
        """The first of *record*'s dependencies not RUNNING; None once all are."""
        for dep in record.depends_on:
            needed = self._names.get(dep)
            if needed is None or state_of(needed.facts) != State.RUNNING:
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
            deps = self._names[name].depends_on
            stack.extend((dep, [*path, dep]) for dep in deps)
        return None


def _root(record: Record) -> Record:
    """The service whose tree *record* is in: itself, if no run spawned it."""
    while record.parent is not None:
        record = record.parent
    return record


def _kind_refusal(service: object) -> TypeError | None:
    """Why *service* is no service that can run; None if it can."""
    if not isinstance(service, Service):
        return TypeError(f"{type(service).__name__} is not a Service")
    if isinstance(service, ScheduledService):
        if isinstance(service, AsyncService):
            return TypeError("a ScheduledService cannot be an AsyncService")
        if type(service).run is not ScheduledService.run:
            return TypeError("a ScheduledService implements tick(), not run()")
    return _async_refusal(service) if isinstance(service, AsyncService) else None


def _async_refusal(service: AsyncService) -> TypeError | None:
    """Why *service* is no async service that can run; None if it can."""
    if is_uninterrupted(service.run):
        return TypeError("an AsyncService's run() cannot be @uninterrupted")
    for step in ("setup", "teardown"):
        if not inspect.iscoroutinefunction(getattr(service, step)):
            return TypeError(f"an AsyncService's {step}() is a coroutine: async def")
    return None
