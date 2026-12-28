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

from ..kind import TaskKind
from .timeout import ReducedTimeout, TimeoutContext, TimeoutPolicy, policy_of


class Reachable(Protocol):
    """What a cancel reads of a task."""

    name: str | None
    kind: TaskKind


class Reach(NamedTuple):
    """A cancel as it reaches the tasks of one scope, or of the runtime."""

    policy: TimeoutPolicy
    default: ReducedTimeout  # the config's, which the policy overrides
    owners: tuple[TimeoutContext, ...]  # those the tasks are a level below, if any
    level: int  # the tasks'
    began: float
    since: float  # from when the tasks' seconds count

    @classmethod
    def of(cls, policy: TimeoutPolicy, default: ReducedTimeout) -> Reach:
        """A cancel with *policy*, from now, at the tasks it is asked for;
        *default* is what one given nothing has."""
        now = time.monotonic()
        return cls(policy, default, (), 0, now, now)

    @classmethod
    def asked(
        cls, timeout: float | TimeoutPolicy | None, default: ReducedTimeout
    ) -> Reach:
        """of() for a cancel()'s argument; refused as checked() refuses one."""
        return cls.of(policy_of(timeout, default), default)

    @classmethod
    def beneath(cls, *owners: TimeoutContext) -> Reach:
        """The cancel that reached *owners*, a level below the lowest of them:
        at the tasks of a scope its one owner owns."""
        o = owners[0]
        level = o.level if len(owners) == 1 else max(each.level for each in owners)
        return cls(o.policy, o.default, owners, level + 1, o.began, o.since)

    def context(self, t: Reachable) -> TimeoutContext:
        """The context of *t*, one of the tasks, its time not given yet."""
        policy, default, owners, level, began, since = self
        return TimeoutContext(
            policy, default, t.name, t.kind, level, 1, owners, began, since
        )


def set_heights(contexts: list[TimeoutContext]) -> None:
    """Set the height of each owner in *contexts*, which come after those of
    their owners."""
    for ctx in reversed(contexts):
        for owner in ctx.owners:
            owner.height = max(owner.height, ctx.height + 1)


def give_times(
    contexts: Iterable[TimeoutContext], interrupt: BaseException | None = None
) -> BaseException | None:
    """Have the policy give each of *contexts* its time, unless it has it; each
    owner comes before what it owns. One a policy fails for has the cancel's
    own, no more than its owner has, and so has each once an interrupt came,
    *interrupt* before or as the policy was asked: it is asked no more.
    Returns the interrupt, else the first failure."""
    failed = interrupt
    for ctx in contexts:
        if not math.isnan(ctx.total):
            continue
        total = math.nan
        if failed is None or isinstance(failed, Exception):
            try:
                total = _checked(ctx.policy.give(ctx))
            except Exception as e:
                failed = failed or e
            except BaseException as e:
                failed = e
        if math.isnan(total):
            total = min(ctx.requested, ctx.limit)
        ctx.timeout, ctx.kill_timeout = _split(ctx, total)
        ctx.total = total
    return failed


def _checked(total: float) -> float:
    """*total*, a policy's answer, as a float; ValueError unless seconds, 0 or
    more."""
    if isinstance(total, bool) or not 0 <= total <= math.inf:
        raise ValueError(f"a policy must give seconds, 0 or more, not {total!r}")
    return float(total)  # a Decimal or a huge int would fail in _split()


def _split(ctx: TimeoutContext, total: float) -> tuple[float, float]:
    """*total* as a timeout and a kill_timeout: in the proportion of the
    policy's own; an owner's exactly for the same total."""
    timeout, kill = ctx.policy.timeout, ctx.policy.kill_timeout or 0.0
    requested = ctx.requested
    if total == requested:
        return timeout, kill
    for owner in ctx.owners:  # with less left than that, as its process was told
        if owner.total == total:
            return owner.timeout, owner.kill_timeout
    if math.isinf(total):
        return total, kill
    if math.isinf(requested):  # no proportion: the kill_timeout itself
        kill = min(kill, total)
        return total - kill, kill
    if not requested:
        return total, 0.0
    timeout = total * (timeout / requested)
    return timeout, total - timeout


def left(ctx: TimeoutContext, seconds: float) -> TimeoutContext:
    """*ctx* with *seconds*, none below 0, left of its timeout from now: as a
    cancel sends it to another process."""
    seconds = max(0.0, seconds)
    total, now = seconds + ctx.kill_timeout, time.monotonic()
    return dataclasses.replace(ctx, total=total, timeout=seconds, since=now)


def due_at(ctx: TimeoutContext, now: float) -> float:
    """When the task of *ctx* is killed: once its timeout has passed since the
    cancel, for one that joins late too; *now* if it has already."""
    return max(now, ctx.since + ctx.timeout)
