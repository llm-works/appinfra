# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A cancel that crosses to another process: the far side gets its policy,
with the seconds left, not a default of its own."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import math
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    FlatTimeout,
    Pool,
    ReducedTimeout,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    TaskKind,
    TimeoutContext,
    TimeoutPolicy,
    this_task,
)
from appinfra.runtime.core.cancel.timeout import policy_of
from tests.helpers.lg import quiet_lg
from tests.helpers.reach import a_chain, seconds
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0
# A cancel's timeout here, far past any wait: no deadline comes due in a test
GIVEN = 60.0
# What the crossing may take of it, at most
SLACK = 10.0
# The config's kill_timeout: what a policy given none of its own has
KILL = local_config().kill_timeout

ONE_WORKER = SchedulerPolicy(min_workers=1, max_workers=1)


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a spawner: a SCHED task goes to its worker."""
    with Runtime(
        quiet_lg(), local_config(), spawner=lambda rt: Scheduler(rt, ONE_WORKER)
    ) as runtime:
        yield runtime


# The child imports these by name: module level


def parked() -> bool:
    """Wait for the task's stop; True once it came."""
    return this_task().stop.wait(DUE)


def refused_by_a_cancelled_scope() -> str:
    """Cancel a scope before anything is spawned in this process, then have it
    refuse a task: with what."""
    with Scope(this_task()) as scope:
        scope.cancel(FlatTimeout(GIVEN))
        try:
            scope.spawn(parked, target=Target.LOCAL)
        except StoppedError as e:
            return str(e)
    return "spawned"


def an_owned_tasks_cancel(up: Chan[None]) -> TimeoutContext | None:
    """Run a task in a scope this one owns, report on *up*, and once this
    task's stop came and that task ended, return the cancel that task got."""
    me = this_task()
    inner = me.spawn(parked, target=Target.LOCAL, scope=Scope(me))
    # The parent's recv() can return, and its cancel come, before this send does
    with contextlib.suppress(StoppedError):
        up.send(None)
    assert this_task().stop.wait(DUE)
    assert inner.join(DUE)
    return inner._t.cancelled  # Private


async def an_owned_tasks_cancel_on_the_loop(up: Chan[None]) -> TimeoutContext | None:
    """an_owned_tasks_cancel(), as a coroutine: its cancel raises at an
    await, the send's or the wait's, each task marked by then."""
    me = this_task()
    inner = me.spawn(parked, target=Target.LOCAL, scope=Scope(me))
    with contextlib.suppress(asyncio.CancelledError):
        await up.asend(None)
        await this_task().stop.stopped(DUE)
    return inner._t.cancelled  # Private


def cancels_one_it_asked_for(up: Chan[None], policy: TimeoutPolicy) -> object:
    """Ask the main runtime for a SCHED task, cancel it with *policy*, and
    return what an_owned_tasks_cancel() there returns."""
    remote = this_task().spawn(an_owned_tasks_cancel, up, target=Target.SCHED)
    up.recv(DUE)
    return remote.cancel(policy).wait(DUE)


def spawns_once_stopped(up: Chan[None]) -> str:
    """Spawn into a scope this task owns, report on *up*, and once its stop
    came, spawn into the scope again: whether that was refused."""
    scope = Scope(this_task())
    this_task().spawn(parked, target=Target.LOCAL, scope=scope)
    with contextlib.suppress(StoppedError):  # as in an_owned_tasks_cancel()
        up.send(None)
    assert this_task().stop.wait(DUE)
    try:
        this_task().spawn(parked, target=Target.LOCAL, scope=scope)
    except StoppedError:
        return "refused"
    return "accepted"


def a_pending_tasks_end(up: Chan[None]) -> tuple[bool, bool]:
    """Hold a pool's one slot with a task deaf to its stop, a second pending
    behind it; report on *up*, and once this task's stop came, whether the
    pending one ended without waiting for the slot, and whether it was called."""
    release, called = threading.Event(), threading.Event()
    pool = Pool(this_task(), 1)
    pool.spawn(release.wait, DUE, target=Target.LOCAL)  # deaf: holds the slot
    pending = pool.spawn(called.set, target=Target.LOCAL)
    with contextlib.suppress(StoppedError):  # as in an_owned_tasks_cancel()
        up.send(None)
    assert this_task().stop.wait(DUE)
    try:
        return pending.join(5.0), called.is_set()  # 5 s: the failure path
    finally:
        release.set()


def a_late_tasks_cancel(up: Chan[None], early: bool) -> TimeoutContext | None:
    """Report on *up*, and once this task's stop came, spawn a task and
    return the cancel it got. *early*: one spawned before the stop too, so
    the child's runtime is there when it comes."""
    if early:
        this_task().spawn(parked, target=Target.LOCAL)
    with contextlib.suppress(StoppedError):  # as in an_owned_tasks_cancel()
        up.send(None)
    assert this_task().stop.wait(DUE)
    late = this_task().spawn(parked, target=Target.LOCAL)
    assert late.join(DUE)
    return late._t.cancelled  # Private


@dataclasses.dataclass(frozen=True)
class HalvedTimeout(TimeoutPolicy):
    """A policy of one's own: half the owner's time a level down, and a field
    of its own, which a crossing keeps."""

    label: str = ""

    def give(self, ctx: TimeoutContext) -> float:
        return ctx.limit / 2 if ctx.owners else ctx.requested


def a_level_down(got: object, policy: TimeoutPolicy) -> bool:
    """True if *got* is what a task a level below one cancelled with *policy*
    gets: that policy, with the seconds left, its owner's known."""
    if not isinstance(got, TimeoutContext) or type(got.policy) is not type(policy):
        return False
    if got.level != 1 or [owner.level for owner in got.owners] != [0]:
        return False
    policy = policy_of(policy, ReducedTimeout(0.0, kill_timeout=KILL))
    most, has = seconds(a_chain(policy, 2)[1])[0], seconds(got)[0]
    return has == most if math.isinf(most) else most - SLACK < has <= most


@pytest.mark.parametrize(
    "policy",
    [FlatTimeout(GIVEN), ReducedTimeout(GIVEN), ReducedTimeout(math.inf)],
    ids=str,
)
@pytest.mark.parametrize(
    ("target", "fn"),
    [
        (Target.ISOLATED, an_owned_tasks_cancel),
        (Target.ISOLATED, an_owned_tasks_cancel_on_the_loop),
        (Target.SCHED, an_owned_tasks_cancel),
    ],
    ids=["process", "process-loop", "worker"],
)
def test_the_far_side_gets_the_cancels_policy(
    rt: Runtime, target: Target, fn: Callable[..., Any], policy: TimeoutPolicy
) -> None:
    """A process task's child, its call sync or not, or a worker's job: the
    task gets the policy, with the seconds left; a task it owns a level down
    of it."""
    up: Chan[None] = Chan(None)
    task = rt.spawn(fn, up, target=target)
    up.recv(DUE)
    assert a_level_down(task.cancel(policy).wait(DUE), policy)


def test_a_cancel_of_a_task_the_child_asked_for_carries_its_policy(
    rt: Runtime,
) -> None:
    """Child -> main through the handle, then main -> worker: FlatTimeout still."""
    up: Chan[None] = Chan(None)
    task = rt.spawn(
        cancels_one_it_asked_for, up, FlatTimeout(GIVEN), target=Target.ISOLATED
    )
    assert a_level_down(task.wait(DUE), FlatTimeout(GIVEN))


@pytest.mark.parametrize(
    ("fn", "kind"),
    [
        (an_owned_tasks_cancel, TaskKind.THREAD),
        (an_owned_tasks_cancel_on_the_loop, TaskKind.LOOP),
    ],
)
def test_a_policy_is_told_what_a_workers_task_runs_as(
    rt: Runtime, fn: Callable[..., Any], kind: TaskKind
) -> None:
    """Here and in the worker."""
    up: Chan[None] = Chan(None)
    task = rt.spawn(fn, up, target=Target.SCHED)
    up.recv(DUE)
    beneath = task.cancel(GIVEN).wait(DUE)
    assert task._t.cancelled.kind is kind  # Private
    assert beneath.owners[0].kind is kind and task.kind is kind


def test_a_policy_of_ones_own_crosses_with_its_fields(rt: Runtime) -> None:
    up: Chan[None] = Chan(None)
    task = rt.spawn(an_owned_tasks_cancel, up, target=Target.ISOLATED)
    up.recv(DUE)
    policy = HalvedTimeout(GIVEN, label="kept")
    got = task.cancel(policy).wait(DUE)
    assert a_level_down(got, policy) and got.policy.label == "kept"


def test_what_has_elapsed_counts_from_the_cancel_across_processes(
    rt: Runtime,
) -> None:
    """The clock both read is the machine's."""
    up: Chan[None] = Chan(None)
    task = rt.spawn(an_owned_tasks_cancel, up, target=Target.ISOLATED)
    up.recv(DUE)
    before = time.monotonic()
    got = task.cancel(GIVEN).wait(DUE)
    assert before <= got.began <= time.monotonic()
    assert got.owners[0].kind is TaskKind.PROCESS


def test_a_childs_scope_is_cancelled_before_its_first_spawn(rt: Runtime) -> None:
    task = rt.spawn(refused_by_a_cancelled_scope, target=Target.ISOLATED)
    assert "scope was cancelled" in task.wait(DUE)


def test_what_a_cancel_overrides_crosses_with_it(rt: Runtime) -> None:
    up: Chan[None] = Chan(None)
    task = rt.spawn(an_owned_tasks_cancel, up, target=Target.ISOLATED)
    up.recv(DUE)
    got = task.cancel(GIVEN).wait(DUE)
    config = local_config()
    assert got.policy.timeout == GIVEN and got.requested == GIVEN + KILL
    assert got.default == ReducedTimeout(config.stop_timeout, kill_timeout=KILL)


@pytest.mark.parametrize("early", [False, True], ids=["no-runtime-yet", "runtime"])
def test_a_task_spawned_after_the_stop_gets_the_cancels_policy(
    rt: Runtime, early: bool
) -> None:
    """A level down, its time counted from the cancel, as one there when the
    Stop came: whether the child had a runtime by then or not."""
    up: Chan[None] = Chan(None)
    task = rt.spawn(a_late_tasks_cancel, up, early, target=Target.ISOLATED)
    up.recv(DUE)
    got = task.cancel(ReducedTimeout(GIVEN)).wait(DUE)
    assert a_level_down(got, ReducedTimeout(GIVEN))
    assert got.since == got.owners[0].since


def test_a_child_told_to_stop_ends_a_pending_task_at_once(rt: Runtime) -> None:
    """As the runtime's own cancel does: not once its gate lets it, never
    called."""
    up: Chan[None] = Chan(None)
    task = rt.spawn(a_pending_tasks_end, up, target=Target.ISOLATED)
    up.recv(DUE)
    assert task.cancel(GIVEN).wait(DUE) == (True, False)


def test_a_child_told_to_stop_refuses_a_spawn_into_an_owned_scope(
    rt: Runtime,
) -> None:
    up: Chan[None] = Chan(None)
    task = rt.spawn(spawns_once_stopped, up, target=Target.ISOLATED)
    up.recv(DUE)
    assert task.cancel(GIVEN).wait(DUE) == "refused"
