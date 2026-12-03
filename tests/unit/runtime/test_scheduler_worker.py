# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler worker's wait for its runners, on runners that only answer
wait(): no process, thread or loop is started."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime import StoppedError
from appinfra.runtime.scheduler.worker import _wait_for


def runner(error: Exception | None = None) -> MagicMock:
    """A runner as _wait_for() uses one: its wait() returns, or raises *error*."""
    task = MagicMock()
    task.wait.side_effect = error
    return task


class TestWaitFor:
    def test_every_runner_is_waited_for_though_one_fails(self) -> None:
        """A runner that failed does not end the wait: the others may still
        run a job, whose outcome is sent before the worker leaves."""
        failed, stopped, fine = (
            runner(ValueError("runner failed")),
            runner(StoppedError("the runner was stopped")),
            runner(),
        )
        with pytest.raises(ValueError, match="runner failed"):
            _wait_for([failed, stopped, fine])
        stopped.wait.assert_called_once_with()
        fine.wait.assert_called_once_with()

    def test_the_first_runner_to_fail_gives_the_error(self) -> None:
        stopped, failed = (
            runner(StoppedError("the runner was stopped")),
            runner(ValueError("runner failed")),
        )
        with pytest.raises(StoppedError, match="the runner was stopped"):
            _wait_for([stopped, failed])
        failed.wait.assert_called_once_with()

    def test_runners_that_all_return_raise_nothing(self) -> None:
        runners = [runner(), runner()]
        _wait_for(runners)
        for each in runners:
            each.wait.assert_called_once_with()
