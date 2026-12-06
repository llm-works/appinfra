# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Which service objects have a run that has not ended."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

from appinfra.service import Service, running


class FakeTask:
    """A task that ends when told to, calling what was registered for it."""

    def __init__(self) -> None:
        self._alive = True
        self._hooks: list[Callable[[Any], None]] = []

    def alive(self) -> bool:
        return self._alive

    def on_end(self, fn: Callable[[Any], None]) -> None:
        self._hooks.append(fn)

    def end(self, hooks: bool = True) -> None:
        self._alive = False
        for fn in self._hooks if hooks else []:
            fn(None)


class Plain(Service):
    """A service that is never run here."""

    name = "plain"

    def __init__(self) -> None:
        self._lg = MagicMock()

    def run(self) -> None:
        """Never run here."""


class Unhashable(Plain):
    """Equal to every other of its kind, and so not hashable."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Unhashable)

    __hash__ = None  # type: ignore[assignment]


class TestStillRuns:
    def test_a_service_never_run_does_not(self):
        assert running.still_runs(Plain()) is None

    def test_one_runs_until_its_task_has_ended(self):
        service, task = Plain(), FakeTask()
        running.runs_as(service, task)  # type: ignore[arg-type]
        refusal = running.still_runs(service)
        assert isinstance(refusal, ValueError)
        assert "'plain' still runs" in str(refusal)
        task.end()
        assert running.still_runs(service) is None

    def test_nothing_is_kept_of_a_run_that_ended(self):
        service, task = Plain(), FakeTask()
        before = running.count()
        running.runs_as(service, task)  # type: ignore[arg-type]
        assert running.count() == before + 1
        task.end()
        assert running.count() == before

    def test_a_task_that_ended_is_not_running_before_its_end_is_told(self):
        """The task's own word decides: the entry is only what finds it."""
        service, task = Plain(), FakeTask()
        running.runs_as(service, task)  # type: ignore[arg-type]
        task.end(hooks=False)
        assert running.still_runs(service) is None

    def test_an_earlier_runs_end_does_not_clear_a_later_run(self):
        service, first, second = Plain(), FakeTask(), FakeTask()
        running.runs_as(service, first)  # type: ignore[arg-type]
        first.end(hooks=False)
        running.runs_as(service, second)  # type: ignore[arg-type]
        first.end()  # told late
        assert running.still_runs(service) is not None
        second.end()

    def test_a_service_is_told_apart_by_what_it_is_not_what_it_equals(self):
        """One that defines __eq__ is not hashable, and equals its like."""
        runs, idle, task = Unhashable(), Unhashable(), FakeTask()
        running.runs_as(runs, task)  # type: ignore[arg-type]
        assert running.still_runs(runs) is not None
        assert running.still_runs(idle) is None
        task.end()
