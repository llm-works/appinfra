# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Scope: the task_type it is made with."""

from __future__ import annotations

from abc import ABCMeta, abstractmethod
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Scheduler, Scope, Task


class Job(Task):
    label: str = ""


class Slotted(Task):
    """A field with no default: unset until its spawner sets it."""

    __slots__ = ("label",)


class EmptySlots(Task):
    """No instance dict at all: its fields can be read, never set."""

    __slots__ = ()
    label: str = ""


class Overrides(Task):
    """Redefines a member the scope stops its tasks with."""

    def cancel(self) -> Task:
        return self


class Allocates(Task):
    """Makes its objects itself."""

    def __new__(cls) -> Allocates:
        return super().__new__(cls)


class Guarded:
    """A mixin whose __setattr__ refuses private names."""

    def __setattr__(self, name: str, value: object) -> None:
        if name.startswith("_"):
            raise AttributeError(name)
        object.__setattr__(self, name, value)


class GuardedFirst(Guarded, Task):
    """The hook from a mixin before Task."""


class GuardedLast(Task, Guarded):
    """The hook from a mixin after Task, which object's would not beat."""


class Sets(Task):
    """Runs its own code on each attribute set."""

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)


class Reads(Task):
    """Runs its own code on each attribute read."""

    def __getattribute__(self, name: str) -> object:
        return object.__getattribute__(self, name)


class Extends(Task):
    """Adds a field and a method of its own."""

    label: str = ""

    def described(self) -> str:
        return f"{self.label} ({self.name})"


class Initialized(Task):
    """Expects an __init__ that a task of it never runs."""

    def __init__(self) -> None:
        self.label = "set"


class Abstract(Task, metaclass=ABCMeta):
    @abstractmethod
    def describe(self) -> str: ...


@pytest.mark.parametrize(
    "task_type, message",
    [
        (object, "must be a Task subclass"),
        (Task._of(MagicMock(), MagicMock()), "must be a Task subclass"),
        (Scheduler, "has an __init__ of its own"),
        (Initialized, "has an __init__ of its own"),
        (Abstract, "is abstract"),
        (Slotted, "has __slots__"),
        (EmptySlots, "has __slots__"),
        (Overrides, "redefines Task.cancel"),
        (Allocates, "redefines Task.__new__"),
        (Sets, "redefines Task.__setattr__"),
        (Reads, "redefines Task.__getattribute__"),
        (GuardedFirst, "redefines Task.__setattr__"),
        (GuardedLast, "redefines Task.__setattr__"),
    ],
    ids=[
        "not a Task",
        "a Task, not a class",
        "Scheduler",
        "own __init__",
        "abstract",
        "slots",
        "empty slots",
        "a Task member",
        "__new__",
        "__setattr__",
        "__getattribute__",
        "a hook from a mixin before Task",
        "a hook from a mixin after Task",
    ],
)
def test_a_task_type_its_tasks_cannot_be_made_of_is_refused(
    task_type: object, message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        Scope(MagicMock(), task_type=task_type)  # type: ignore[arg-type]


@pytest.mark.parametrize("task_type", [Task, Job, Extends])
def test_task_and_a_subclass_are_taken(task_type: type[Task]) -> None:
    Scope(MagicMock(), task_type=task_type)
