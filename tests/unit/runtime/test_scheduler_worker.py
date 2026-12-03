# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler worker's wait for its runners and its control loop, on channels
that only answer recv() or iteration: no process, thread or loop is started."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import StoppedError, StopToken, TaskDone
from appinfra.runtime.scheduler.worker import CANCEL, _control, _wait_for


def end(error: BaseException | None = None) -> TaskDone:
    """A runner's end as it comes on the channel, with *error* or none."""
    return TaskDone(task_id=1, name=None, result=None, error=error)


def running() -> StopToken:
    """The token of a worker nothing has stopped."""
    return StopToken()


def stopped() -> StopToken:
    """The token of a worker told to stop."""
    token = StopToken()
    token.stop()
    return token


def ended(*ends: TaskDone) -> MagicMock:
    """The runners' channel as _wait_for() uses it: each recv() returns the
    next of *ends*."""
    chan = MagicMock()
    chan.recv.side_effect = list(ends)
    return chan


class TestWaitFor:
    def test_a_runner_failing_ends_the_wait_with_its_error(self) -> None:
        """A failed runner reported nothing for the job it lost: the wait
        ends at once, the other runners not waited for, which idle never
        end."""
        chan = ended(end(ValueError("runner failed")))
        with pytest.raises(ValueError, match="runner failed"):
            _wait_for(chan, 3, running())
        assert chan.recv.call_count == 1

    def test_a_runner_ending_as_stopped_does_not_end_the_wait(self) -> None:
        """An end the worker's stop gave a runner is no failure: the runners
        after it are waited for, one may run a job whose outcome is sent
        before the worker leaves. The first of them is what is raised."""
        chan = ended(
            end(StoppedError("the first runner was stopped")),
            end(),
            end(StoppedError("the last runner was stopped")),
        )
        with pytest.raises(StoppedError, match="the first runner was stopped"):
            _wait_for(chan, 3, stopped())
        assert chan.recv.call_count == 3

    def test_a_stopped_error_of_a_runners_own_ends_the_wait(self) -> None:
        """A runner ending with StoppedError while the worker runs was not
        stopped by it: a failure as any, the other runners not waited for."""
        chan = ended(end(StoppedError("raised in the runner's receive")))
        with pytest.raises(StoppedError, match="raised in the runner's receive"):
            _wait_for(chan, 3, running())
        assert chan.recv.call_count == 1

    def test_a_runner_failing_after_one_was_stopped_gives_its_error(self) -> None:
        chan = ended(
            end(StoppedError("the runner was stopped")),
            end(ValueError("runner failed")),
        )
        with pytest.raises(ValueError, match="runner failed"):
            _wait_for(chan, 3, stopped())

    def test_runners_that_all_return_raise_nothing(self) -> None:
        chan = ended(end(), end())
        _wait_for(chan, 2, running())
        assert chan.recv.call_count == 2


def stopped_after(*messages: tuple[str, int]) -> Iterator[Any]:
    """A control channel's iteration: *messages*, then the worker's stop
    ends the wait for the next."""
    yield from messages
    raise StoppedError("task stopped")


class TestControl:
    def test_the_workers_stop_cancels_every_running_job(self) -> None:
        """The control loop cancels the jobs running as its wait ends with
        the worker's stop: on its own thread, not on the one that stops the
        worker's token, which must not wait for the jobs' lock."""
        control, running = MagicMock(), MagicMock()
        control.__iter__.return_value = stopped_after((CANCEL, 7))
        with pytest.raises(StoppedError, match="task stopped"):
            _control(control, running)
        running.cancel.assert_called_once_with(7)
        running.cancel_all.assert_called_once_with()
