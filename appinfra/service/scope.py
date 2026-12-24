# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The scope a Services holds its services in: a cancel goes down their
dependencies, not to all at once."""

from __future__ import annotations

from graphlib import TopologicalSorter
from itertools import chain

from ..runtime import Scope, ScopeCancel, Task
from .book import Book, Node
from .task import ServiceTask


class ServicesScope(Scope[ServiceTask]):
    """The services' scope: a cancel, whatever it comes from, tells each
    service once all those depending on it have ended."""

    book: Book
    """What knows the services: the manager's, set before the first is spawned."""

    def on_cancel(self, cancel: ScopeCancel) -> None:
        """Hold each service below those it depends on, and tell the ones none
        depends on. What is in no dependency is told as this returns, and so is
        what the services spawned beside them."""
        # With none running, no cancel comes here: the manager stops the starts
        # then, in stop_restarts()
        nodes = self.book.stop_starts()
        tasks, needs = self._graph(nodes)
        held: dict[str, Task] = {}
        for name in TopologicalSorter(needs).static_order():
            below = [held[needed] for needed in needs.get(name, ())]
            cancel.hold(tasks[name], below=below)
            held[name] = tasks[name]
        depended_on = set(chain.from_iterable(needs.values()))
        for name, task in held.items():
            if name not in depended_on:
                cancel.tell(task)

    def _graph(
        self, nodes: dict[str, Node]
    ) -> tuple[dict[str, Task], dict[str, list[str]]]:
        """The task of each service of *nodes* still running, by name, and of
        those that depend on another of them, the names of these."""
        found = {name: self.task(node.task_id) for name, node in nodes.items()}
        tasks = {name: task for name, task in found.items() if task is not None}
        needs: dict[str, list[str]] = {}
        for name in tasks:
            if needed := [n for n in nodes[name].depends_on if n in tasks]:
                needs[name] = needed
        return tasks, needs
