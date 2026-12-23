# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task in a Scope made in a child, spawned in another process: what the
main process tells each such child (Adding), and one the child's runtime
cannot hold."""

from __future__ import annotations

import pickle
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime.core import child as child_module
from appinfra.runtime.core.cancel.node import Branch
from appinfra.runtime.core.child import _InChildRuntime
from appinfra.runtime.core.cross import Added, Adding
from appinfra.runtime.core.cross.controls import LinkSide
from appinfra.runtime.core.cross.frames import Receivers, TaskEnd, TaskStop
from appinfra.runtime.core.cross.handle import CANCEL
from appinfra.runtime.core.kind import TaskKind
from appinfra.runtime.core.sent import PLAIN
from appinfra.runtime.errors import NotRunningError
from tests.helpers.rt_io import as_rt_io

ADDED = Added(7, 3, "sibling", TaskKind.THREAD, PLAIN)


class Run:
    """A fake Crossing: real receivers, frames kept as sent, posts at once."""

    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.receivers = Receivers((TaskStop,))
        io, endpoint = MagicMock(), MagicMock()
        io.call_soon.side_effect = lambda fn: fn()
        endpoint.encode_handed.side_effect = lambda v: (pickle.dumps(v), None)
        self.side: Any = LinkSide(io, endpoint, self.send, self.receivers)

    def send(self, frame: Any, handing: Any = None) -> None:
        self.sent.append(frame)


def adding(*runs: Run) -> Adding:
    crossings: Any = runs
    return Adding(MagicMock(), crossings, ADDED)


class TestAdding:
    def test_a_child_that_refuses_the_task_has_it_cancelled_once_spawned(self) -> None:
        run, task = Run(), MagicMock()
        with as_rt_io():
            told = adding(run)
            assert run.sent == [ADDED]
            run.receivers.control(TaskStop(ADDED.key, CANCEL))
            told.follow(task)
        task.cancel.assert_called_once_with()

    def test_a_child_gone_already_has_it_cancelled_the_others_told(self) -> None:
        gone, run, task = Run(), Run(), MagicMock()
        gone.receivers.link_ended()
        with as_rt_io():
            adding(gone, run).follow(task)
        assert (gone.sent, run.sent) == ([], [ADDED])
        task.cancel.assert_called_once_with()

    def test_the_handle_of_a_task_never_spawned_ends(self) -> None:
        run = Run()
        with as_rt_io():
            adding(run).unspawned()
        _, end = run.sent
        assert isinstance(end, TaskEnd)
        assert pickle.loads(end.data) == (None, None, False)


class TestHoldAdded:
    def held(self, monkeypatch: pytest.MonkeyPatch, scope: Any) -> tuple[list, Any]:
        """What the child refuses of an Added whose spawner is in *scope*, and
        its runtime."""
        refused: list[Added] = []
        monkeypatch.setattr(child_module, "refuse_added", refused.append)
        runtime = MagicMock(spec=_InChildRuntime, _lg=MagicMock())
        runtime.binding_of.return_value = scope
        with as_rt_io():
            _InChildRuntime._hold_added(runtime, ADDED)
        return refused, runtime

    def test_one_whose_spawner_has_ended_here_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refused, _ = self.held(monkeypatch, MagicMock())
        assert refused == [ADDED]

    @pytest.mark.parametrize(
        ("error", "warned"), [(NotRunningError("ended"), 0), (TypeError("class"), 1)]
    )
    def test_one_its_scope_cannot_hold_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception, warned: int
    ) -> None:
        """Said, unless it is only that the runtime ends."""
        scope = MagicMock(spec=Branch)
        scope._hold_running.side_effect = error
        refused, runtime = self.held(monkeypatch, scope)
        assert refused == [ADDED]
        assert runtime._lg.warning.call_count == warned
