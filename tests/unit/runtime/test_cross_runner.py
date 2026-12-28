# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runner: the side of a run's link a task runs on, as its handle on the
other side stops it; a stop asked before the task is followed, and a runner
made once the link has ended."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from appinfra.runtime.core.cancel.timeout import FlatTimeout
from appinfra.runtime.core.cross import runner as runner_module
from appinfra.runtime.core.cross.controls import LinkSide
from appinfra.runtime.core.cross.frames import Receivers, TaskEnd, TaskFrame, TaskStop
from appinfra.runtime.core.cross.handle import CANCEL, KILL
from appinfra.runtime.core.cross.runner import Runner
from tests.helpers.reach import context
from tests.helpers.rt_io import as_rt_io


class Side:
    """A fake side of a link: posts kept to run by hand, frames kept as sent,
    and real receivers."""

    def __init__(self) -> None:
        self.posted: list[Callable[[], None]] = []
        self.sent: list[TaskFrame] = []
        self.receivers = Receivers((TaskStop,))
        io = MagicMock()
        io.call_soon.side_effect = self.posted.append
        self.link = LinkSide(
            io, MagicMock(), lambda frame, _: self.sent.append(frame), self.receivers
        )

    def run_posted(self) -> None:
        """Run what was posted, as rt-io would."""
        posted, self.posted = self.posted, []
        with as_rt_io():
            for fn in posted:
                fn()


def runner_on(side: Side, owned: bool = False) -> Runner:
    return Runner(MagicMock(), 7, side.link, outcome=True, owned=owned)


class TestAStopBeforeTheTaskIsFollowed:
    def test_waits_for_the_task_then_stops_it(self) -> None:
        side, task, ctx = Side(), MagicMock(), context(FlatTimeout(2.0))
        runner = runner_on(side)
        with as_rt_io():
            runner.stop_at(CANCEL, ctx)
        runner.follow(task)
        task._cancel_as.assert_not_called()  # posted, not called by follow()
        side.run_posted()
        task._cancel_as.assert_called_once_with(ctx)

    def test_the_hardest_of_several_is_kept(self) -> None:
        side, task = Side(), MagicMock()
        runner = runner_on(side)
        with as_rt_io():
            for level in (CANCEL, KILL, CANCEL):
                runner.stop_at(level, None)
        runner.follow(task)
        side.run_posted()
        task.kill.assert_called_once_with()
        task.cancel.assert_not_called()
        task._cancel_as.assert_not_called()

    def test_one_that_comes_by_frame_waits_too(self) -> None:
        side, task = Side(), MagicMock()
        runner = runner_on(side)
        assert runner.register()
        with as_rt_io():
            side.receivers.control(TaskStop(7, KILL))
        runner.follow(task)
        side.run_posted()
        task.kill.assert_called_once_with()


class TestAStopOnceTheTaskIsFollowed:
    def test_stops_it_at_once(self) -> None:
        side, task, ctx = Side(), MagicMock(), context(FlatTimeout(2.0))
        runner = runner_on(side)
        runner.follow(task)
        with as_rt_io():
            runner.stop_at(CANCEL, ctx)
        task._cancel_as.assert_called_once_with(ctx)
        assert side.posted == []


class TestARunnerOnceTheLinkHasEnded:
    def test_is_not_registered(self) -> None:
        side = Side()
        side.receivers.link_ended()
        assert not runner_on(side).register()

    def test_an_owned_task_is_cancelled(self) -> None:
        side, task = Side(), MagicMock()
        side.receivers.link_ended()
        runner = runner_on(side, owned=True)
        if not runner.register():  # as serve() does
            runner.link_ended()
        runner.follow(task)
        side.run_posted()  # the cancel, posted as the link's end came
        task.cancel.assert_called_once_with()  # this side's default

    def test_one_not_owned_runs_on(self) -> None:
        side, task = Side(), MagicMock()
        side.receivers.link_ended()
        runner = runner_on(side, owned=False)
        if not runner.register():
            runner.link_ended()
        runner.follow(task)
        side.run_posted()
        task.cancel.assert_not_called()
        task._cancel_as.assert_not_called()
        task.kill.assert_not_called()


def failed_with_a_long_trace() -> MagicMock:
    """A task, followed, whose call raised an error with a long traceback."""
    try:
        raise ValueError("m" * 2000)
    except ValueError as e:
        error = e
    task = MagicMock()
    task._t.lost, task._t.stopped = False, False
    task._t.result, task._t.exception = None, error
    return task


class TestATaskEnd:
    @pytest.mark.parametrize("cancelled", [True, False])
    def test_a_cancel_after_the_end_is_not_told(self, cancelled: bool) -> None:
        """Of a task followed once it has ended: what its end settled is."""
        side, task = Side(), MagicMock()
        task._t.lost, task._t.ended, task._t.exception = False, True, None
        task._t.ended_cancelled = cancelled
        task._t.cancelled_so_far.return_value = True  # one came since
        task._when_returned.side_effect = lambda fn: fn()  # at once, as it has
        side.link.endpoint.encode_handed.return_value = b"", MagicMock()
        runner_on(side).follow(task)
        [end] = side.sent
        assert isinstance(end, TaskEnd) and end.cancelled is cancelled

    def test_its_trace_is_cut_to_the_room_its_end_leaves(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The trace travels next to the encoded end, in one frame: what does
        not fit is cut, never the whole end dropped."""
        monkeypatch.setattr(runner_module, "MAX_PAYLOAD", 4000)
        side, task = Side(), failed_with_a_long_trace()
        side.link.endpoint.encode_handed.return_value = b"x" * 3000, MagicMock()
        runner_on(side).follow(task)
        [returned] = task._when_returned.call_args.args
        returned()
        [end] = side.sent
        assert isinstance(end, TaskEnd) and end.trace is not None
        assert len(end.data) + len(end.trace.encode()) <= 4000
        assert end.trace.endswith("more characters]")
