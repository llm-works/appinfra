# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""How the manager judges a service's end, and why a wait for it ran out."""

from __future__ import annotations

from collections.abc import Callable

from ..runtime import StoppedError, TaskDone
from .errors import (
    DependencyNotRunningError,
    HealthTimeoutError,
    NotStartedError,
    RunError,
    SetupError,
)
from .messages import Record
from .state import State

# What a service stopped while it waited for its dependencies ends with
NEVER_STARTED = "stopped before it started"


def final(record: Record, end: TaskDone) -> tuple[State, BaseException | None]:
    """The state a service leaves in, and its error, from how its task ended."""
    if record.failure is not None:
        return State.FAILED, record.failure
    if end.error is None:
        return (State.STOPPED, StoppedError()) if record.told else (State.DONE, None)
    if isinstance(end.error, StoppedError):
        return State.STOPPED, end.error
    return State.FAILED, end.error


def came_up(record: Record) -> bool:
    """True if a ready() wait on *record* is answered with its state."""
    return record.state in (State.RUNNING, State.DONE)


def startup_error(record: Record) -> BaseException:
    """Why *record*'s service, no longer starting, did not come up."""
    error = record.raised_error()
    if isinstance(error, (SetupError, RunError)):
        return error
    if record.state != State.FAILED:
        return RunError(record.name, "stopped during startup")
    failure = RunError(record.name, f"exited during startup: {error}")
    failure.__cause__ = error
    return failure


def not_ended(record: Record) -> Callable[[float], Exception]:
    """Why a wait for *record*'s end ran out."""
    return lambda _timeout: TimeoutError(f"service '{record.name}' has not ended")


def not_stopped(record: Record, timeout: float) -> Exception:
    """Why a stop()'s wait for *record* to leave ran out."""
    return TimeoutError(f"service '{record.name}' did not stop in {timeout}s")


def lost(record: Record) -> RunError:
    """What a service left to itself, its thread still running, ended with."""
    return RunError(record.name, "lost: still running after its stop")


def not_up(record: Record, timeout: float) -> Exception:
    """Why a ready() wait ran out: the dependency still waited for, a task its
    spawner has not run yet, or health."""
    if record.waiting_on is not None:
        return DependencyNotRunningError(record.name, record.waiting_on)
    if not record.began:
        return NotStartedError(record.name)
    return HealthTimeoutError(record.name, timeout)
