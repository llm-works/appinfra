# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The child's controls and a link's receivers of task frames."""

from __future__ import annotations

import pytest

from appinfra.runtime import StopSignal
from appinfra.runtime.core.cancel.timeout import (
    FlatTimeout,
    ReducedTimeout,
    TimeoutContext,
)
from appinfra.runtime.core.cross.controls import Added, Stop, _ChildControls
from appinfra.runtime.core.cross.frames import (
    Receivers,
    TaskEnd,
    TaskFrame,
    TaskStop,
    TaskUnspawned,
)
from appinfra.runtime.core.kind import TaskKind
from appinfra.runtime.core.sent import PLAIN
from tests.helpers.reach import context


class Kept:
    """A receiver that keeps the frames it gets, and counts the link's ends."""

    def __init__(self) -> None:
        self.frames: list[TaskFrame] = []
        self.ends = 0

    def control(self, frame: TaskFrame) -> None:
        self.frames.append(frame)

    def link_ended(self) -> None:
        self.ends += 1


class TestChildControls:
    def test_a_control_frame_they_do_not_know_is_refused(self) -> None:
        stop = StopSignal()
        with pytest.raises(TypeError, match="unknown control frame: tuple"):
            _ChildControls(stop).control(("stray", 1))
        assert not stop.is_set()

    def test_a_task_frame_of_the_parents_direction_is_refused(self) -> None:
        """A TaskUnspawned goes child -> parent: the child takes none."""
        with pytest.raises(TypeError, match="unknown control frame: TaskUnspawned"):
            _ChildControls(StopSignal()).control(TaskUnspawned(1))

    def test_an_added_goes_to_the_runtimes_function(self) -> None:
        got: list[Added] = []
        controls = _ChildControls(StopSignal())
        added = Added(2, 1, None, TaskKind.THREAD, PLAIN)
        with pytest.raises(TypeError, match="unknown control frame: Added"):
            controls.control(added)  # no runtime: it names a task of none
        controls.on_added = got.append
        controls.control(added)
        assert got == [added]

    def test_a_stop_before_the_handler_is_replayed_as_it_came(self) -> None:
        """As the child starts, a Stop may come before its main registers
        what cancels its tasks: that gets it then, its time counted from
        when it was sent."""
        stop, got = StopSignal(), []
        controls, ctx = (
            _ChildControls(stop),
            context(ReducedTimeout(10.0, kill_timeout=1.0)),
        )
        controls.control(Stop(ctx))
        controls.at_stop(got.append)
        assert stop.is_set() and len(got) == 1 and got[0] is ctx

    def test_the_links_end_before_the_handler_is_replayed(self) -> None:
        got: list[TimeoutContext | None] = []
        controls = _ChildControls(StopSignal())
        controls.link_ended()
        controls.at_stop(got.append)
        assert got == [None]

    def test_a_stop_after_the_handler_reaches_it_once(self) -> None:
        got: list[TimeoutContext | None] = []
        controls, ctx = _ChildControls(StopSignal()), context(FlatTimeout(3.0))
        controls.at_stop(got.append)
        controls.control(Stop(ctx))
        assert got == [ctx]

    def test_a_task_stop_reaches_the_receiver_of_its_task(self) -> None:
        controls, kept = _ChildControls(StopSignal()), Kept()
        controls.receivers.add(7, kept)
        controls.control(TaskStop(7, 2))
        assert kept.frames == [TaskStop(7, 2)]


class TestReceivers:
    def test_a_frame_goes_to_the_receiver_of_its_key_only(self) -> None:
        receivers, seven, eight = Receivers((TaskStop,)), Kept(), Kept()
        receivers.add(7, seven)
        receivers.add(8, eight)
        assert receivers.control(TaskStop(7, 1))
        assert (seven.frames, eight.frames) == ([TaskStop(7, 1)], [])

    def test_a_frame_for_no_receiver_is_dropped(self) -> None:
        """Its task's handle ended, or was never made: taken, and nothing done."""
        receivers, kept = Receivers((TaskStop,)), Kept()
        receivers.add(7, kept)
        receivers.remove(7)
        assert receivers.control(TaskStop(7, 1))
        assert receivers.control(TaskStop(9, 1))
        assert kept.frames == []

    def test_a_frame_of_a_type_not_taken_is_not_routed(self) -> None:
        receivers, kept = Receivers((TaskStop,)), Kept()
        receivers.add(7, kept)
        assert not receivers.control(TaskEnd(7, b"", None, False))
        assert not receivers.control(("stray", 7))
        assert kept.frames == []

    def test_the_links_end_is_told_each_receiver_once(self) -> None:
        receivers, seven, eight = Receivers((TaskStop,)), Kept(), Kept()
        receivers.add(7, seven)
        receivers.add(8, eight)
        receivers.link_ended()
        receivers.link_ended()
        assert (seven.ends, eight.ends) == (1, 1)

    def test_once_the_link_ended_nothing_is_routed(self) -> None:
        receivers, kept = Receivers((TaskStop,)), Kept()
        receivers.add(7, kept)
        receivers.link_ended()
        assert not receivers.add(8, Kept())
        assert receivers.control(TaskStop(7, 1))
        assert kept.frames == []
