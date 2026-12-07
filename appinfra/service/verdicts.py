# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""How the manager judges a service's end, and why a wait for it ran out."""

from __future__ import annotations

import asyncio

from ..runtime import StoppedError, TaskDone
from .errors import (
    DependencyNotRunningError,
    HealthTimeoutError,
    NotStartedError,
    RunError,
    SetupError,
    message_of,
)
from .facts import Facts
from .state import State, Verdict

# What a service stopped while it waited for its dependencies ends with
NEVER_STARTED = "stopped before it started"


def final(facts: Facts, end: TaskDone) -> tuple[State, BaseException | None]:
    """The state a service leaves in, and its error, from how its task ended."""
    if end.error is None:
        told = facts.stopping.is_settled()
        return (State.STOPPED, StoppedError()) if told else (State.DONE, None)
    if isinstance(end.error, StoppedError):
        return State.STOPPED, end.error
    if isinstance(end.error, asyncio.CancelledError):
        return State.FAILED, _foreign_cancel(facts.name, end.error)
    return State.FAILED, end.error


def _foreign_cancel(name: str, cancel: asyncio.CancelledError) -> RunError:
    """The failure of service *name*, which ended on a *cancel* not its own.
    Raised as it is, it would pass for a cancel of whoever waits for the service."""
    failure = RunError(name, f"raised a cancel it was not given: {message_of(cancel)}")
    failure.__cause__ = cancel
    return failure


def never_started() -> Verdict:
    """What a service stopped before it started leaves with."""
    return Verdict(State.STOPPED, None, StoppedError(NEVER_STARTED))


def up_as_it_left(name: str, left: Verdict) -> Verdict:
    """What a service's ``healthy`` is settled with as it leaves by *left*
    without having come up: DONE if its run returned, else why it did not come up."""
    if left.state == State.DONE:
        return Verdict(State.DONE, None, None)
    return Verdict(left.state, None, startup_error(name, left))


def startup_error(name: str, left: Verdict) -> BaseException:
    """Why service *name*, which left by *left*, did not come up."""
    error = left.error
    if isinstance(error, (SetupError, RunError)):
        return error
    if left.state != State.FAILED:
        return RunError(name, "stopped during startup")
    assert error is not None  # it failed
    failure = RunError(name, f"exited during startup: {message_of(error)}")
    failure.__cause__ = error
    return failure


def abandoned(name: str) -> RunError:
    """What a service left to itself, its thread still running, ended with."""
    return RunError(name, "abandoned: still running after its stop")


def not_up(facts: Facts, waiting_on: str | None, timeout: float) -> Exception:
    """Why a healthy() wait ran out: the dependency *waiting_on*, still waited
    for, a run not started yet, or health."""
    if waiting_on is not None:
        return DependencyNotRunningError(facts.name, waiting_on)
    if not facts.started.is_settled():
        return NotStartedError(facts.name)
    return HealthTimeoutError(facts.name, timeout)
