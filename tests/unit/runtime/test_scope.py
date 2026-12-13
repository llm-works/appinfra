# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Scope: the task_type it is made with."""

from __future__ import annotations

from abc import ABCMeta, abstractmethod
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Scheduler, Scope, Task


class Job(Task):
    __slots__ = ("label",)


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
    ],
    ids=["not a Task", "a Task, not a class", "Scheduler", "own __init__", "abstract"],
)
def test_a_task_type_its_tasks_cannot_be_made_of_is_refused(
    task_type: object, message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        Scope(MagicMock(), task_type=task_type)  # type: ignore[arg-type]


@pytest.mark.parametrize("task_type", [Task, Job])
def test_task_and_a_subclass_are_taken(task_type: type[Task]) -> None:
    Scope(MagicMock(), task_type=task_type)
