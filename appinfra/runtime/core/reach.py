# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A cancel on its way from task to task: the TimeoutContext each gets, and
the time its policy gives it."""

from __future__ import annotations

import dataclasses
import math
import time
from collections.abc import Iterable
from typing import NamedTuple, Protocol

from ..timeout import TimeoutContext, TimeoutPolicy
from .kind import TaskKind


class Reachable(Protocol):
    """What a cancel reads of a task."""

    name: str | None
    kind: TaskKind


class Reach(NamedTuple):
    """A cancel as it reaches the tasks of one scope, or of the runtime."""

    policy: TimeoutPolicy
    owners: tuple[TimeoutContext, ...]  # the task that owns the scope, if reached
    level: int  # the tasks'
    began: float

    @classmethod
    def of(cls, policy: TimeoutPolicy) -> Reach:
        """A cancel with *policy*, from now, at the tasks it is asked for."""
        return cls(policy, (), 0, time.monotonic())

    @classmethod
    def beneath(cls, owner: TimeoutContext) -> Reach:
        """The cancel that reached *owner*, at the tasks of a scope it owns."""
        return cls(owner.policy, (owner,), owner.level + 1, owner.began)

    def context(self, t: Reachable) -> TimeoutContext:
        """The context of *t*, one of the tasks, its time not given yet."""
        policy, owners, level, began = self
        return TimeoutContext(policy, t.name, t.kind, level, 1, owners, began)


# What a task is cancelled with: a cancel()'s argument; or inside the runtime,
# a cancel under way: as it reaches the task's scope, or the task's own
# context, its time given, as it comes from another process
Cancels = float | TimeoutPolicy | Reach | TimeoutContext | None


def set_heights(contexts: list[TimeoutContext]) -> None:
    """Set the height of each owner in *contexts*, which come after those of
    their owners."""
    for ctx in reversed(contexts):
        for owner in ctx.owners:
            owner.height = max(owner.height, ctx.height + 1)


def give(contexts: Iterable[TimeoutContext]) -> Exception | None:
    """Have the policy give each of *contexts* its time, unless it has it. One
    a policy fails for has the cancel's own, no more than its owner has; the
    first such failure is returned."""
    failed: Exception | None = None
    for ctx in contexts:
        if ctx.total is not None:
            continue
        if ctx.owners:  # one that joins late may come before its owner has its
            failed = give(ctx.owners) or failed
        try:
            total = _checked(ctx.policy.give(ctx))
        except Exception as e:
            total, failed = min(ctx.given, ctx.limit), failed or e
        ctx.timeout, ctx.kill_timeout = _split(ctx, total)
        ctx.total = total  # last: with it, the other two are there
    return failed


def _checked(total: float) -> float:
    """*total*, a policy's answer; ValueError unless seconds, 0 or more."""
    if isinstance(total, bool) or not 0 <= total <= math.inf:
        raise ValueError(f"a policy must give seconds, 0 or more, not {total!r}")
    return total


def _split(ctx: TimeoutContext, total: float) -> tuple[float, float]:
    """*total* as a timeout and a kill_timeout: in the proportion of the
    policy's own; an owner's exactly for the same total."""
    timeout, kill = ctx.policy.timeout, ctx.policy.kill_timeout or 0.0
    given = timeout + kill
    if total == given:
        return timeout, kill
    for owner in ctx.owners:  # with less left than given, as its process was told
        if owner.total == total and owner.timeout is not None:
            return owner.timeout, owner.kill_timeout or 0.0
    if math.isinf(total):
        return total, kill
    if math.isinf(given):  # no proportion: the kill_timeout itself
        kill = min(kill, total)
        return total - kill, kill
    if not given:
        return total, 0.0
    timeout = total * (timeout / given)
    return timeout, total - timeout


def left(ctx: TimeoutContext, seconds: float) -> TimeoutContext:
    """*ctx* with *seconds*, none below 0, left of its timeout: as a cancel
    sends it to another process."""
    kill = ctx.kill_timeout
    if kill is None:
        kill = ctx.policy.kill_timeout or 0.0
    seconds = max(0.0, seconds)
    return dataclasses.replace(
        ctx, total=seconds + kill, timeout=seconds, kill_timeout=kill
    )
