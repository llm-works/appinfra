# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""How long a cancel gives a task, and what it gives what the task owns."""

from __future__ import annotations

import dataclasses
import math
import pickle
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..kind import TaskKind


def check_kill_timeout(seconds: float) -> float:
    """*seconds* as a float; ValueError unless a finite number, 0 or more, also
    as that float."""
    try:
        valid = not isinstance(seconds, bool) and 0 <= seconds < math.inf
        if valid and (number := float(seconds)) < math.inf:
            return number
    except OverflowError:  # an int too large for one
        pass
    raise ValueError(
        f"kill_timeout must be a finite number of seconds, 0 or more, not {seconds!r}"
    )


def _check_timeout(seconds: float) -> float:
    """*seconds* as a float; ValueError unless a number, 0 or more."""
    try:
        if not isinstance(seconds, bool) and 0 <= seconds <= math.inf:
            return float(seconds)
    except OverflowError:  # an int too large for one
        pass
    raise ValueError(
        f"a timeout must be a number of seconds, 0 or more, not {seconds!r}"
    )


# Not frozen: a cancel makes one per task it reaches, and a frozen one takes
# three times as long to make
@dataclass(slots=True)
class TimeoutContext:
    """A task a cancel reaches, as its TimeoutPolicy sees it: written by the
    runtime, to be read only.

    Attributes:
        policy: The cancel's policy.
        default: The policy of a cancel() given nothing: the runtime config's
            values, which the cancel's own override.
        name: The task's name, if it has one.
        kind: What it runs as.
        level: How far beneath the task or scope cancelled; 0 for that itself.
            One held below others (ScopeCancel.hold()) is a level beneath them.
        height: The levels from it down, its own included: 1 with nothing
            beneath it in its process.
        owners: What waits for it to end: the task that owns its scope, or in
            its place those it is held below.
        began: When the cancel came, in time.monotonic() seconds, which every
            process of a machine shares.
        since: From when its seconds count, on that clock: when the cancel
            came, or was sent to its process, also for a task that joins later.
        total: Seconds it has in all, once its policy has given them, as an
            owner's has; math.nan until then, as the two next.
        timeout: Those of total before it is killed.
        kill_timeout: Those of total after, before it is lost.
    """

    policy: TimeoutPolicy
    default: ReducedTimeout
    name: str | None
    kind: TaskKind
    level: int = 0
    height: int = 1
    owners: tuple[TimeoutContext, ...] = ()
    began: float = 0.0
    since: float = 0.0
    total: float = math.nan
    timeout: float = math.nan
    kill_timeout: float = math.nan

    @property
    def elapsed(self) -> float:
        """Seconds since the cancel."""
        return time.monotonic() - self.began

    @property
    def requested(self) -> float:
        """The cancel's own total, its timeout and kill_timeout: as it was
        asked for, however much of it has passed."""
        return self.policy.timeout + (self.policy.kill_timeout or 0.0)

    @property
    def limit(self) -> float:
        """Seconds, counted from since, until the first of its owners is
        killed; math.inf with none."""
        return min((o.timeout for o in self.owners), default=math.inf)


@dataclass(frozen=True)
class TimeoutPolicy(ABC):
    """A cancel's timeout: seconds a task has to end before it is killed,
    math.inf for no kill, and *kill_timeout* seconds more before it is lost,
    None for the runtime config's; give() is what each task reached gets.

    Raises:
        ValueError: For a timeout that is not a number of seconds, 0 or more,
            or a kill_timeout that is not a finite one.
    """

    timeout: float
    kill_timeout: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        # Kept as floats: a cancel calculates with them once it is under way.
        # Set past the frozen dataclass's own __setattr__
        object.__setattr__(self, "timeout", _check_timeout(self.timeout))
        if self.kill_timeout is not None:
            kill = check_kill_timeout(self.kill_timeout)
            object.__setattr__(self, "kill_timeout", kill)

    @abstractmethod
    def give(self, ctx: TimeoutContext) -> float:
        """Seconds the task of *ctx* has in all, counted from ctx.since, to end
        and, once killed, to be lost: split between the two as this policy's
        own are, or for the same total as its owner's, as the owner's is.
        Asked for an owner before what it owns, on the cancelling thread: it
        must be quick. A task may be asked for again: the answer is to depend
        on *ctx* alone."""


@dataclass(frozen=True)
class FlatTimeout(TimeoutPolicy):
    """Every level gets the same timeout."""

    def give(self, ctx: TimeoutContext) -> float:
        """What its owner has, down from the cancel's own."""
        return ctx.owners[0].total if ctx.owners else ctx.requested


@dataclass(frozen=True)
class ReducedTimeout(TimeoutPolicy):
    """Each level down gets *share* of its owner's timeout, for its timeout
    and its kill_timeout together: it is lost, at the latest, before its
    owner's timeout is up, and the owner keeps the rest for itself. The
    default policy.

    Raises:
        ValueError: Also for a share outside (0, 1].
    """

    share: float = 0.7

    def __post_init__(self) -> None:
        super().__post_init__()
        given = self.share
        # Above 0 also as the float it is kept as
        if isinstance(given, bool) or not 0 < given <= 1 or not float(given):
            raise ValueError(f"share must be in (0, 1], not {given!r}")
        object.__setattr__(self, "share", float(given))

    def give(self, ctx: TimeoutContext) -> float:
        """*share* of its owner's timeout; the cancel's own total with none."""
        return self.share * ctx.limit if ctx.owners else ctx.requested


def checked(
    timeout: float | TimeoutPolicy | None,
) -> float | TimeoutPolicy | None:
    """*timeout* as given, a cancel() argument.

    Raises:
        ValueError: For seconds that are not a number, 0 or more.
        TypeError: For a policy that does not pickle: it could not cross to
            the processes a cancel reaches.
    """
    if isinstance(timeout, TimeoutPolicy):
        try:
            pickle.dumps(timeout)
        except Exception as e:
            raise TypeError(f"timeout policy does not pickle: {timeout!r}") from e
    elif timeout is not None:
        ReducedTimeout(timeout)  # validates
    return timeout


def policy_of(
    timeout: float | TimeoutPolicy | None, default: TimeoutPolicy
) -> TimeoutPolicy:
    """The policy a cancel() argument gives: *default* for None, *default*
    with the seconds as its timeout, its share too; a policy as it is, its
    share its own, and with *default*'s kill_timeout if it has none.
    Refused as checked() refuses one."""
    if timeout is None:
        return default
    if not isinstance(timeout, TimeoutPolicy):
        return dataclasses.replace(default, timeout=timeout)
    checked(timeout)
    if timeout.kill_timeout is None:
        return dataclasses.replace(timeout, kill_timeout=default.kill_timeout)
    return timeout
