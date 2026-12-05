# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler worker's wait for its runners, its control loop and what its
shutdown hook is told, on channels that only answer recv() or iteration and a
patched task: no process, thread or loop is started."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from appinfra.runtime import (
    SchedulerHooks,
    StoppedError,
    StopToken,
    TaskDone,
    WorkerInfo,
)
from appinfra.runtime.scheduler import worker
from appinfra.runtime.scheduler.worker import CANCEL, _control, _Running, _wait_for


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
        before the worker leaves. The first of them is what is returned."""
        chan = ended(
            end(StoppedError("the first runner was stopped")),
            end(),
            end(StoppedError("the last runner was stopped")),
        )
        stop = _wait_for(chan, 3, stopped())
        assert str(stop) == "the first runner was stopped"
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
        assert _wait_for(chan, 2, running()) is None
        assert chan.recv.call_count == 2


def stopped_after(*messages: tuple[str, int]) -> Iterator[Any]:
    """A control channel's iteration: *messages*, then the worker's stop
    ends the wait for the next."""
    yield from messages
    raise StoppedError("task stopped")


class TestControl:
    def test_it_cancels_the_jobs_asked_for_until_the_workers_stop(self) -> None:
        """The control loop cancels each job it is told to, and the worker's
        stop ends it: the jobs running then stop with the worker's token,
        not through the control loop."""
        control = MagicMock()
        running = MagicMock(spec=_Running)
        control.__iter__.return_value = stopped_after((CANCEL, 7))
        with pytest.raises(StoppedError, match="task stopped"):
            _control(control, running)
        assert running.mock_calls == [call.cancel(7)]


class Records(SchedulerHooks):
    """Keeps the WorkerInfo its shutdown is called with."""

    def __init__(self) -> None:
        self.ending: WorkerInfo | None = None

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        self.ending = worker


class TestWork:
    def test_a_stop_set_as_the_runners_ended_is_stopping(self) -> None:
        """Runners that drained closed lanes end without the stop, which may
        be set by then: the shutdown hook is told it is stopping."""
        hooks = Records()
        me = MagicMock(token=stopped())
        with (
            patch.object(worker, "this_task", return_value=me),
            patch.object(worker, "_serve", return_value=None),
        ):
            worker.work(1, MagicMock(), MagicMock(), MagicMock(), (1, 1), hooks, False)
        assert hooks.ending is not None and hooks.ending.stopping
