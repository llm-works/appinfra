# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every part of the Owner reads: the states a started service is in, and
the plain functions its steps and answers share."""

from __future__ import annotations

import contextlib
from typing import Any

from ....runtime import Chan, ChanClosedError, StoppedError, TaskDone, this_task
from ...base import Service
from ...errors import DependencyFailedError, RunError, SetupError
from ...state import State
from ..runner import UNSET, Returned, Runner

# States in which a service has started and is, or was, healthy
UP = (State.RUNNING, State.IDLE, State.DONE)

# Seconds between two health checks of a service starting
_HEALTH_INTERVAL = 0.1


def _current(runner: Runner, m: TaskDone) -> bool:
    """True if *m* ends *runner*'s current setup or run, not an older one."""
    return runner._task is not None and runner._task.id == m.task_id


def _in_setup(runner: Runner) -> bool:
    """True while *runner*'s current step is its setup()."""
    task = runner._task
    return task is not None and (task.name or "").endswith("/setup")


def _end_token(runner: Runner) -> None:
    """The service will not run on: stop its token, so work started on it
    ends before teardown() waits for it, and detach it from the root's."""
    token = runner.service.stopping
    token.stop()
    token.detach()


def _overrides(service: Service, method: str) -> bool:
    """True if *service* overrides Service.*method*: the default does nothing,
    and needs no task to run it."""
    return getattr(type(service), method) is not getattr(Service, method)


def _setup_error(runner: Runner, error: BaseException) -> BaseException:
    """What *runner*'s setup task ended with, as a SetupError: a stop or a
    non-Exception stays as it is."""
    if isinstance(error, StoppedError) or not isinstance(error, Exception):
        return error
    return SetupError.of(runner.name, error)


def _poll_health(service: Service) -> bool:
    """Health task: ask is_healthy() every _HEALTH_INTERVAL seconds, waiting on
    this task's token, which the run's ends.

    Returns:
        True once healthy; False if the run ended first.
    """
    token = this_task().token
    while not token.is_set():
        if service.is_healthy():
            return True
        token.wait(_HEALTH_INTERVAL)
    return False


def _back_off(delay: float) -> None:
    """Backoff and deadline task: wait out *delay* seconds, unless this task's
    token stops first.

    Raises:
        StoppedError: If stopped first, as a stopped task ends.
    """
    if this_task().token.wait(delay):
        raise StoppedError()


def _startup_error(runner: Runner) -> BaseException:
    """Why *runner*, no longer starting, did not become healthy."""
    error = runner.exception
    # A RunError is one already: _fail() keeps the first it is given
    if isinstance(error, (SetupError, DependencyFailedError, RunError)):
        return error
    if runner.state != State.FAILED:
        return RunError(runner.name, "stopped during startup")
    if error is None:
        return RunError(runner.name, "exited during startup")
    failure = RunError(runner.name, f"exited during startup: {error}")
    failure.__cause__ = error
    return failure


def _task_id() -> int | None:
    """The id of the task the caller runs in; None outside any task."""
    try:
        return this_task().id
    except RuntimeError:
        return None


def _end_of(runner: Runner) -> object:
    """How *runner*, gone from the runtime, ended, as result() replies:
    Returned(value) if DONE, StoppedError if STOPPED, else its error."""
    if runner.state == State.DONE:
        return Returned(None if runner._result is UNSET else runner._result)
    if runner.state == State.STOPPED:
        return StoppedError(f"service '{runner.name}' was stopped")
    if runner.state == State.FAILED:
        error = runner.exception
        return error if error is not None else _startup_error(runner)
    # Left behind by a stop that gave up on it: the runtime has stopped
    return RunError(runner.name, "the runtime stopped before it ended")


def _reply(reply: Chan[Any], value: object) -> None:
    """Answer a request; its caller may have stopped waiting (a timeout), and
    a reply channel holds the one answer, so the send never waits."""
    with contextlib.suppress(TimeoutError, ChanClosedError):
        reply.send(value, timeout=0)
