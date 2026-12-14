# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runner: the side of a run's link a task runs on, as its handle on the
other side stops it; a stop asked before the task is followed, and a runner
made once the link has ended."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock

from appinfra.runtime.core.cross.controls import LinkSide
from appinfra.runtime.core.cross.frames import Receivers, TaskFrame, TaskStop
from appinfra.runtime.core.cross.remote import _CANCEL, _KILL, Runner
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
        self.link = LinkSide(io, MagicMock(), self.sent.append, self.receivers)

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
        side, task = Side(), MagicMock()
        runner = runner_on(side)
        with as_rt_io():
            runner.stop_at(_CANCEL)
        runner.follow(task)
        task.cancel.assert_not_called()  # posted, not called by follow()
        side.run_posted()
        task.cancel.assert_called_once_with()

    def test_the_hardest_of_several_is_kept(self) -> None:
        side, task = Side(), MagicMock()
        runner = runner_on(side)
        with as_rt_io():
            for level in (_CANCEL, _KILL, _CANCEL):
                runner.stop_at(level)
        runner.follow(task)
        side.run_posted()
        task.kill.assert_called_once_with()
        task.cancel.assert_not_called()

    def test_one_that_comes_by_frame_waits_too(self) -> None:
        side, task = Side(), MagicMock()
        runner = runner_on(side)
        assert runner.register()
        with as_rt_io():
            side.receivers.control(TaskStop(7, _KILL))
        runner.follow(task)
        side.run_posted()
        task.kill.assert_called_once_with()


class TestAStopOnceTheTaskIsFollowed:
    def test_stops_it_at_once(self) -> None:
        side, task = Side(), MagicMock()
        runner = runner_on(side)
        runner.follow(task)
        with as_rt_io():
            runner.stop_at(_CANCEL)
        task.cancel.assert_called_once_with()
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
        task.cancel.assert_called_once_with()

    def test_one_not_owned_runs_on(self) -> None:
        side, task = Side(), MagicMock()
        side.receivers.link_ended()
        runner = runner_on(side, owned=False)
        if not runner.register():
            runner.link_ended()
        runner.follow(task)
        side.run_posted()
        task.cancel.assert_not_called()
        task.kill.assert_not_called()
