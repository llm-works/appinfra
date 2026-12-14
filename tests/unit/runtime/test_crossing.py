# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The child's controls, a link's receivers of task frames, and _once(): a
callable that runs its function for the first caller only."""

from __future__ import annotations

import gc
import weakref

import pytest

from appinfra.runtime import StopSignal
from appinfra.runtime.core.cross.controls import _ChildControls, _once
from appinfra.runtime.core.cross.frames import (
    Receivers,
    TaskEnd,
    TaskFrame,
    TaskStop,
    TaskUnspawned,
)


class Counts:
    """A callable that counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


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
        assert not receivers.control(TaskEnd(7, b"", None))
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


class TestOnce:
    def test_runs_the_function_for_the_first_call_only(self) -> None:
        counts = Counts()
        call = _once(counts)
        call()
        call()
        assert counts.calls == 1

    def test_lets_the_function_go_once_it_has_run(self) -> None:
        """A later trigger can hold the callable long after (a relay stuck
        on a record): it no longer holds what the function holds."""
        counts = Counts()
        gone = weakref.ref(counts)
        call = _once(counts)
        call()
        del counts
        gc.collect()
        assert gone() is None
        call()  # a later trigger: nothing to run
