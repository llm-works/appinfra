# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scope as another process has it: its name, its task_type and where it was
made."""

from __future__ import annotations

import pickle
from collections.abc import Callable
from typing import NamedTuple

from .task import Task


class SentClass:
    """A Scope's task_type on its way to another process, restored there on
    first use: a class that process cannot import fails only the spawn that
    needs it. TypeError, as made, for a class that does not pickle."""

    __slots__ = ("_name", "_data", "_made")

    def __init__(self, made: type[Task]) -> None:
        self._name = f"{made.__module__}.{made.__qualname__}"
        try:
            self._data = pickle.dumps(made)  # by reference: module and name
        except (pickle.PicklingError, AttributeError, TypeError) as e:
            raise TypeError(
                f"task_type {made.__qualname__} cannot be sent to another "
                "process: define it at module level"
            ) from e
        self._made: type[Task] | None = made

    def __reduce__(self) -> tuple[Callable[..., SentClass], tuple[str, bytes]]:
        """Pickled as its name and bytes: restored where it is used."""
        return (_sent, (self._name, self._data))

    @property
    def made(self) -> type[Task] | None:
        """The class, if this process has it yet."""
        return self._made

    def get(self) -> type[Task]:
        """The class; TypeError if this process cannot import it."""
        made = self._made
        if made is None:
            try:
                made = self._made = pickle.loads(self._data)
            except Exception as e:
                raise TypeError(
                    f"task_type {self._name} cannot be imported in this process: "
                    "define it in a module it can import, not under "
                    'if __name__ == "__main__":'
                ) from e
        return made


def _sent(name: str, data: bytes) -> SentClass:
    """A SentClass as it arrives: its class not restored yet."""
    sent = object.__new__(SentClass)
    sent._name, sent._data, sent._made = name, data, None
    return sent


PLAIN = SentClass(Task)  # that of a task in no Scope, or one of Task


class InScope(NamedTuple):
    """A Scope as another process needs it: one of the main process, to a
    process task's child or a Scheduler's worker; one made in a child, to the
    main process. InScope(None, PLAIN) is no Scope."""

    name: str | None  # of a task spawned without one
    task_type: SentClass  # the class the Scope makes its tasks objects of
    # The process tasks in whose children it, and the Scopes around it, were
    # made, as the main process knows them
    made_in: tuple[int, ...] = ()
    # The task that owns it, or if none does the nearest Scope around it there
    # that one does, by its id in the main process; None for no task
    owner: int | None = None
    # Whether it, or a Scope around it there, says when its tasks are told of a
    # cancel (Scope.on_cancel()): left to its process
    orders: bool = False
