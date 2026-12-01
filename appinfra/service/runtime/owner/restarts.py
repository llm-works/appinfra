# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Restarts: a failed service's backoff, and the attempt that follows it."""

from __future__ import annotations

from ....runtime import TaskDone
from ...errors import DependencyFailedError
from ...state import State
from ..runner import Runner
from .base import Base
from .common import _back_off, _startup_error


class Restarts(Base):
    """The restart attempts of a failed service, per its policy."""

    def _retry(self, runner: Runner) -> None:
        """Arm the next restart attempt if the policy allows one, else let the
        failed service go."""
        if runner.can_restart and not self._closing:
            self._restarting.add(runner.name)
            task = self._step(runner, "backoff", _back_off, runner.restart_delay)
            self._backoffs[runner.name] = task
            return
        self._fail(runner, _startup_error(runner))
        self._let_go(runner)

    def _on_backoff(self, runner: Runner, m: TaskDone) -> None:
        """The backoff ended: make the restart attempt, unless a stop ended it.
        A stop_service() handled after the backoff finished, its end still
        queued, cancelled nothing: its recorded stop ends the restart too. A
        service stopped while it waited, by stop_service(), stop() or its
        parent's stop, ends STOPPED, its hooks told, and leaves the runtime:
        no run is left to end."""
        task = self._backoffs.get(runner.name)
        if task is None or task.id != m.task_id:
            return
        del self._backoffs[runner.name]
        stopped = self._closing or runner in self._stops or runner in self._stop_asked
        if m.error is not None or stopped:
            self._restarting.discard(runner.name)
            if stopped:
                runner._move(State.STOPPED)
                self._let_go(runner)
            return
        runner._retries += 1
        down = self._deps.down(runner.service)
        if down is not None:
            # The start rule holds for a restart too: with a dependency down the
            # attempt fails, and the next, if any, follows after its backoff
            runner._error = DependencyFailedError(runner.name, down)
            self._retry(runner)
            return
        runner.service.stopping = self._token_for(runner)
        self._begin(runner)
