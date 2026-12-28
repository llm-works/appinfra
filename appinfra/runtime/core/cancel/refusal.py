# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A spawn refused because of a cancel or kill: its error says what that was
of, so that a task it ends is known to end for its own stop, though that may
be set only later."""

from __future__ import annotations

from typing import Any, NamedTuple, Protocol, TypeVar

from ...errors import NotRunningError, StoppedError
from .node import Branch, Member, was_reached

E = TypeVar("E", StoppedError, NotRunningError)


class RunsTasks(Protocol):
    """A runtime's Tree."""

    def runs(self, t: Any) -> bool:
        """Whether *t* is one of the runtime's tasks, and still runs."""


class Cancelled(NamedTuple):
    """What was cancelled: a scope, the task that owns it, or a runtime; and
    whether by a kill, of which no on_cancel() is told."""

    what: Branch[Any] | Member | RunsTasks
    killed: bool

    def __reduce__(self) -> tuple[type[None], tuple[()]]:
        """As None: an error crosses to another process without it."""
        return type(None), ()


def with_cancel(error: E, of: Cancelled | None) -> E:
    """*error*, for a spawn refused as *of* was cancelled; None: for no cancel."""
    vars(error)["_cancelled"] = of
    return error


def cancel_of(error: BaseException) -> Cancelled | None:
    """What with_cancel() was given with *error*; None for any other error, a
    user's too, whose attribute of that name is its own."""
    kind = type(error)
    if kind is not StoppedError and kind is not NotRunningError:
        return None  # a user's class: none of its code is run, no == either
    of = vars(error).get("_cancelled")
    return of if type(of) is Cancelled else None


def is_to_reach(cancelled: Cancelled, t: Member) -> bool:
    """Whether the cancel of *cancelled* is to reach *t*, or has: not while an
    on_cancel() has still to tell *t* of it. Without the lock, as *t*'s call
    ends: *t* is where it was spawned until it has ended."""
    what, scope = cancelled.what, t.held_by
    held_up = not cancelled.killed and not was_reached(t)
    while scope is not None:
        if held_up and scope._passes_on():
            return False
        if what is scope or what is scope._owner_task():
            return True
        scope = scope._outer()
    return not isinstance(what, Branch | Member) and what.runs(t)
