# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Every order of a started process task's events: its child's Report, its
link's end, the child's exit, the end of its log socket, rt-io's end, and a
cancel() or hard_stop(). In each, the task ends once, at the event that ends
it, with the outcome the order gives. No thread and no process: each event is
called as rt-io, or the thread that stops the task, calls it."""

from __future__ import annotations

import functools
import pickle
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ProcessConfig, ProcessExitError, StopSignal
from appinfra.runtime.core import process as process_module
from appinfra.runtime.core.cross import Report
from appinfra.runtime.core.cross.frames import Receivers, TaskEnd, TaskUnspawned
from tests.helpers.orders import orders
from tests.helpers.rt_io import as_rt_io, run_as_rt_io

EXITCODE = 3
RESULT = 7

# R: the child's Report arrives; L: its link ends, every frame handled; X: its
# sentinel is readable; A: its log socket ends, every record on it handled;
# D: rt-io ends with the child still watched; C: cancel(); K: hard_stop()
SETTLES = "LXA"
IO_ENDS = ("D", "DL", "DA", "DLA")
STOPS = ("", "C", "K")


def possible(order: str) -> bool:
    """Whether rt-io can deliver *order*: the Report comes on the link, before
    its end; the log socket's end comes on rt-io, so not after rt-io's end;
    the sentinel's watch runs on_ready or on_shut, never both."""
    at = order.index
    if "R" in order and "L" in order and at("R") > at("L"):
        return False
    if "A" in order and "D" in order and at("A") > at("D"):
        return False
    return not ("D" in order and "X" in order)


# Each possible order, with and without a Report and a stop
ORDERS = orders(((SETTLES, *IO_ENDS), ("", "R"), STOPS), possible)


def cases() -> list[Any]:
    """Each order; one where rt-io ends, with the child exited or still alive."""
    return [
        pytest.param(order, alive, id=f"{order}-{'alive' if alive else 'exited'}")
        for order in ORDERS
        for alive in ((False, True) if "D" in order else (False,))
    ]


@dataclass(frozen=True)
class Expected:
    """What an order gives: where the task ends, and how."""

    ends_at: int  # the index of the event that ends it
    reported: bool  # its outcome is the Report's
    stopped: bool  # else: stopped, or failed with ProcessExitError
    let_go: bool  # the child was reaped, and is held no more
    stop_sent: bool  # the child was sent its Stop
    killed: bool  # the child was sent SIGKILL


def expected(order: str, alive_at_io_end: bool) -> Expected:
    """The oracle: what *order* gives, from the task's documented rules."""
    at = order.index
    # The outcome is recorded, and the child is gone for the task, here
    recorded = at("D") if "D" in order else max(at("L"), at("X"))
    ends_at = at("D") if "D" in order else max(recorded, at("A"))
    reaped = "D" not in order or not alive_at_io_end
    stop = next((e for e in order if e in "CK"), None)
    stopped_first = stop is not None and at(stop) < recorded
    killed = "K" in order and (at("K") < recorded or not reaped)
    reported = "R" in order and at("R") < recorded
    return Expected(
        ends_at=ends_at,
        reported=reported,
        stopped=not reported and stopped_first,
        let_go=reaped,
        stop_sent=stopped_first,
        killed=killed,
    )


class Run:
    """A started process task with a fake child and crossing, and its events."""

    def __init__(self, alive_at_io_end: bool) -> None:
        self.ends: list[Any] = []
        self.child = MagicMock()
        self.child.exitcode = None if alive_at_io_end else EXITCODE
        self.child.join.side_effect = self._joined
        self.crossing = MagicMock()
        self.crossing.receivers = Receivers((TaskEnd, TaskUnspawned))  # as made
        self.task = process_module._ProcessTask(
            lg=MagicMock(),
            io=MagicMock(),
            relay=MagicMock(),
            peers=MagicMock(),
            answer=MagicMock(),
            spawner=MagicMock(),
            config=ProcessConfig(),
            on_end=self.ends.append,
            task_id=1,
            name=None,
            fn=len,
            args=(),
            stop=StopSignal(),
            derive_lg=None,
        )
        self.task._crossing = self.crossing  # as _start_child() makes them
        self.task._publish(self.child)
        self.events: dict[str, Callable[[], None]] = {
            "R": self._report,
            "L": functools.partial(run_as_rt_io, self.task.link_ended),
            "X": self._exited,
            "A": functools.partial(run_as_rt_io, self.task._log_end),
            "D": functools.partial(run_as_rt_io, self.task._io_ended),
            "C": self.task.cancel,
            "K": self.task.hard_stop,
        }

    def _joined(self, timeout: float | None = None) -> None:
        """A join with no timeout reaps the child: its exit code is in."""
        if timeout is None:
            self.child.exitcode = EXITCODE

    def _report(self) -> None:
        with as_rt_io():
            self.task.control(Report(pickle.dumps((RESULT, None, False))))

    def _exited(self) -> None:
        self.child.exitcode = EXITCODE
        with as_rt_io():
            self.task._child_exited()


@pytest.mark.parametrize(("order", "alive_at_io_end"), cases())
def test_the_task_ends_once_as_the_order_gives(
    order: str, alive_at_io_end: bool
) -> None:
    want, run = expected(order, alive_at_io_end), Run(alive_at_io_end)
    for i, event in enumerate(order):
        run.events[event]()
        assert len(run.ends) == (1 if i >= want.ends_at else 0), f"after {event}"
        assert run.task.join(0) == (i >= want.ends_at)
    task = run.task
    if want.reported:
        assert (task.result, task.exception, task.stopped) == (RESULT, None, False)
    elif want.stopped:
        assert (task.exception, task.stopped) == (None, True)
    else:
        assert isinstance(task.exception, ProcessExitError) and not task.stopped
    assert (task._process is None) == want.let_go
    assert run.child.close.mock_calls == []  # another thread may be polling it
    assert run.crossing.stop_child.call_count == int(want.stop_sent)
    assert run.child.kill.call_count == int(want.killed)


def test_a_control_frame_the_task_does_not_know_is_refused() -> None:
    run = Run(alive_at_io_end=True)
    with as_rt_io(), pytest.raises(TypeError, match="unknown control frame: tuple"):
        run.task.control(("stray", 1))


def test_every_kind_of_order_is_played() -> None:
    """Both ends of the task, a Report and a stop on either side of each event,
    and none that rt-io cannot deliver."""
    played = set(ORDERS)
    assert {"LXA", "XLA", "ALX", "XAL", "RLXA", "ARLX"} <= played
    assert {"D", "DL", "LD", "RDL", "DRL", "AD", "ADL", "LAD"} <= played
    assert {"CLXA", "LCXA", "LXCA", "LXAC", "KD", "DK"} <= played
    assert not {"LRXA", "XD", "DX", "DA", "LDA"} & played
