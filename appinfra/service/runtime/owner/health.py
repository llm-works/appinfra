# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Health: the check of a service starting, which moves it to RUNNING and
starts what waits on it."""

from __future__ import annotations

import functools

from ....runtime import StoppedError, TaskDone
from ...state import State
from .. import child as child_process
from ..runner import Runner
from .base import Base
from .common import _poll_health, _reply


class Health(Base):
    """The health check of each service starting."""

    def _watch(self, runner: Runner) -> None:
        """Check *runner*'s health on a task, if it is starting and none does
        yet; its token, the run's, ends the check with the run."""
        if runner.state != State.STARTING or runner.name in self._health:
            return
        child = self._children.get(runner)
        token = runner.service.stopping
        if child is not None:
            check = functools.partial(child_process.wait_healthy, child.healthy)
        else:
            check = functools.partial(_poll_health, runner.service)
        self._health[runner.name] = self._step(runner, "health", check, token=token).id

    def _on_health(self, runner: Runner, m: TaskDone) -> None:
        """A health check ended: a healthy service STARTING runs, and starts
        what waited on it; a check that raised fails the start. A run already
        ended (its token stopped) is not promoted: its own end settles it."""
        if self._health.get(runner.name) != m.task_id:
            return
        del self._health[runner.name]
        if runner.state != State.STARTING or runner.service.stopping.is_set():
            return
        if m.error is not None and not isinstance(m.error, StoppedError):
            self._lg.warning(
                "service health check failed",
                extra={"service": runner.name, "exception": m.error},
            )
            runner._error = m.error
            self._end_run(runner, runner.policy.stop_timeout)
        elif m.result is True:
            runner._retries = 0
            self._restarting.discard(runner.name)
            runner._move(State.RUNNING)
            for reply in self._ready.pop(runner, ()):
                _reply(reply, None)
            self._start_waiters(runner.name)
