# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Task.state: what the handle's record says of the task."""

from __future__ import annotations

import sys
from dataclasses import make_dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    FlatTimeout,
    NotRunningError,
    RuntimeFailedError,
    StoppedError,
    Task,
    TaskState,
)
from appinfra.runtime.core.task import _Task
from tests.helpers.reach import cancel_with


def record(**fields: Any) -> SimpleNamespace:
    """A task's record, placed and running unless *fields* say otherwise."""
    stop = MagicMock()
    stop.is_set.return_value = fields.pop("stop", False)
    state = {
        "lost": False,
        "ended": False,
        "stopped": False,
        "exception": None,
        "acceptance": True,
        "tells_outcome": True,
    }
    return SimpleNamespace(stop=stop, **(state | fields))


@pytest.mark.parametrize(
    "fields, state",
    [
        ({"acceptance": None}, TaskState.PENDING),
        ({}, TaskState.RUNNING),
        ({"stop": True}, TaskState.STOPPING),
        ({"stop": True, "acceptance": None}, TaskState.STOPPING),
        ({"ended": True, "stop": True}, TaskState.SUCCEEDED),
        ({"ended": True, "stop": True, "exception": ValueError()}, TaskState.FAILED),
        ({"ended": True, "stop": True, "stopped": True}, TaskState.STOPPED),
        ({"ended": True, "stop": True, "lost": True}, TaskState.LOST),
        ({"lost": True, "stop": True}, TaskState.LOST),
        ({"ended": True, "stop": True, "tells_outcome": False}, TaskState.ENDED),
        (
            {"ended": True, "stop": True, "tells_outcome": False, "stopped": True},
            TaskState.STOPPED,
        ),
    ],
    ids=[
        "not placed",
        "placed",
        "told to stop",
        "told to stop before it was placed",
        "returned",
        "raised",
        "stopped",
        "lost",
        "lost, its end hooks still running",
        "ended, its outcome elsewhere",
        "stopped, its outcome elsewhere",
    ],
)
def test_the_state_is_read_from_the_record(
    fields: dict[str, Any], state: TaskState
) -> None:
    assert Task._of(MagicMock(), record(**fields)).state is state


RAISES = property(lambda _: sys.exit())


def own(base: type[Exception], **names: Any) -> Any:
    """An error of a user's class, whose _cancelled is not the runtime's."""
    return type("Own", (base,), {"_cancelled": False, **names})()


# Raises as its __traceback__ is set
FROZEN = make_dataclass("Own", [], bases=(ValueError,), frozen=True)()


@pytest.mark.parametrize("stop", ["none", "coming", "set"])
@pytest.mark.parametrize(
    ("error", "stops"),
    [
        (StoppedError(), True),
        (NotRunningError(), False),
        (RuntimeFailedError("appinfra-rt-io"), False),
        (ValueError(), False),
        (own(ValueError), False),
        (FROZEN, False),
        (own(StoppedError), True),
    ],
    ids=["stopped", "not running", "runtime failed", "other"]
    + ["own", "frozen", "own stopped"],
)
def test_only_a_stopped_error_ends_a_task_for_its_stop(
    error: Exception, stops: bool, stop: str
) -> None:
    """Its stop is coming once a cancel has reached it. A NotRunningError no
    cancel is named on may be another's failure: a Scheduler raises one."""
    reached = cancel_with(FlatTimeout(1.0)) if stop == "coming" else None
    task: Any = record(stop=stop == "set", cancelled=reached, held_by=None)
    task.stop_signals = _Task.stop_signals
    _Task._raised(task, error)
    assert task.stopped is (stops and stop != "none")
    assert (task.exception is None) is task.stopped


class NotCompared(type):
    """Of a class that raises as it is compared."""

    __hash__ = type.__hash__

    def __eq__(cls, _: object) -> bool:
        sys.exit()


@pytest.mark.parametrize("name", ["__class__", "__dict__"])
@pytest.mark.parametrize("base", [ValueError, StopIteration])
def test_an_error_is_recorded_without_running_code_of_its_class(
    base: type[Exception], name: str
) -> None:
    """It may raise. No error with such a __class__ is a parameter: it would stay
    in gc.get_objects(), and other tests ask the class of all those."""
    error: Any = NotCompared("Own", (base,), {name: RAISES})()
    error._cancelled = own(ValueError, __class__=RAISES)
    task: Any = record(id=7)
    task.stop_signals = _Task.stop_signals
    _Task._raised(task, error)
    recorded = task.exception if base is ValueError else task.exception.__cause__
    assert recorded is error


class LostBetweenReads(SimpleNamespace):
    """A record its loss completes on just after the first read of lost or
    ended: that read sees the task running, every later one lost and ended."""

    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if name in ("lost", "ended") and not super().__getattribute__("flipped"):
            self.flipped = self.lost = self.ended = True
        return value


def test_an_unplaced_task_ending_between_reads_never_reads_running() -> None:
    """Its end completes just after the stop is read: the stop set, then the
    acceptance settled as an error, as _end() writes them."""
    t = record(acceptance=None)

    def ends_after_this_read() -> bool:
        t.acceptance = ValueError("never placed")
        return False

    t.stop.is_set.side_effect = ends_after_this_read
    assert Task._of(MagicMock(), t).state is TaskState.PENDING


def test_a_loss_completing_between_reads_never_reads_succeeded() -> None:
    fields = record(stop=True).__dict__ | {"flipped": False}
    assert Task._of(MagicMock(), LostBetweenReads(**fields)).state is TaskState.LOST
