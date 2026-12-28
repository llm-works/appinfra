# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a cancel gives the tasks it reaches, for tests of its policy."""

from __future__ import annotations

import math
from typing import NamedTuple

from appinfra.runtime import ReducedTimeout, TaskKind, TimeoutContext, TimeoutPolicy
from appinfra.runtime.core.cancel.reach import Reach, give_times, set_heights

# What a cancel() given nothing has here
DEFAULT = ReducedTimeout(5.0, kill_timeout=1.0)


class Named(NamedTuple):
    """A task, as a cancel reads it."""

    name: str | None = None
    kind: TaskKind = TaskKind.THREAD


def cancel_with(policy: TimeoutPolicy) -> Reach:
    """A cancel with *policy*, at the tasks it is asked for."""
    return Reach.of(policy, DEFAULT)


def context(policy: TimeoutPolicy, name: str | None = None) -> TimeoutContext:
    """The context of a task cancelled with *policy*, its time given."""
    ctx = cancel_with(policy).context(Named(name))
    assert give_times([ctx]) is None
    return ctx


def a_chain(policy: TimeoutPolicy, depth: int) -> list[TimeoutContext]:
    """The contexts of *depth* tasks, each in a scope the one before owns, the
    first cancelled with *policy*: their time given."""
    chain = [cancel_with(policy).context(Named())]
    while len(chain) < depth:
        chain.append(Reach.beneath(chain[-1]).context(Named()))
    set_heights(chain)
    assert give_times(chain) is None
    return chain


def seconds(ctx: TimeoutContext | None) -> tuple[float, float]:
    """The timeout and the kill_timeout *ctx* was given."""
    assert ctx is not None and not math.isnan(ctx.total)
    return ctx.timeout, ctx.kill_timeout
