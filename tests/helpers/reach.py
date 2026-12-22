# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a cancel gives the tasks it reaches, for tests of its policy."""

from __future__ import annotations

from typing import NamedTuple

from appinfra.runtime import TaskKind, TimeoutContext, TimeoutPolicy
from appinfra.runtime.core.reach import Reach, give, set_heights


class Named(NamedTuple):
    """A task, as a cancel reads it."""

    name: str | None = None
    kind: TaskKind = TaskKind.THREAD


def context(policy: TimeoutPolicy, name: str | None = None) -> TimeoutContext:
    """The context of a task cancelled with *policy*, its time given."""
    ctx = Reach.of(policy).context(Named(name))
    assert give([ctx]) is None
    return ctx


def a_chain(policy: TimeoutPolicy, depth: int) -> list[TimeoutContext]:
    """The contexts of *depth* tasks, each in a scope the one before owns, the
    first cancelled with *policy*: their time given."""
    chain = [Reach.of(policy).context(Named())]
    while len(chain) < depth:
        chain.append(Reach.beneath(chain[-1]).context(Named()))
    set_heights(chain)
    assert give(chain) is None
    return chain


def seconds(ctx: TimeoutContext | None) -> tuple[float, float]:
    """The timeout and the kill_timeout *ctx* was given."""
    assert ctx is not None and ctx.total is not None
    assert ctx.timeout is not None and ctx.kill_timeout is not None
    return ctx.timeout, ctx.kill_timeout
