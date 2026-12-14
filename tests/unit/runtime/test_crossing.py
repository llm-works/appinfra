# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The child's controls, and _once(): a callable that runs its function for
the first caller only."""

from __future__ import annotations

import gc
import weakref

import pytest

from appinfra.runtime import StopSignal
from appinfra.runtime.core.crossing import _ChildControls, _once


class Counts:
    """A callable that counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


class TestChildControls:
    def test_a_control_frame_they_do_not_know_is_refused(self) -> None:
        stop = StopSignal()
        with pytest.raises(TypeError, match="unknown control frame: tuple"):
            _ChildControls(stop).control(("stray", 1))
        assert not stop.is_set()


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
