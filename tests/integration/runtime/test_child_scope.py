# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scope made in a process task's child, or in a worker, holds what its tasks
spawn, whatever process they run in: it lists, stops and waits for each."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    Target,
    Task,
    TaskKind,
    this_task,
)
from appinfra.runtime.chan.link import Control
from appinfra.runtime.core.cross.controls import Added, _Child
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a step expected now may take: the failure path
DUE = 30.0

LOCAL, SCHED, ISOLATED = Target.LOCAL, Target.SCHED, Target.ISOLATED

# One worker with room for all: a job's sub-jobs run in the process it is in
ONE_WORKER = SchedulerPolicy(min_workers=1, max_workers=1, sync_slots=8)

# Where a member of the scope runs, and what it spawns
PAIRS = [
    (LOCAL, LOCAL),
    (ISOLATED, LOCAL),
    (ISOLATED, ISOLATED),
    (ISOLATED, SCHED),
    (SCHED, LOCAL),
    (SCHED, SCHED),
    (SCHED, ISOLATED),
]


@pytest.fixture
def rt() -> Iterator[Runtime]:
    with Runtime(
        quiet_lg(), local_config(), spawner=lambda rt: Scheduler(rt, ONE_WORKER)
    ) as runtime:
        yield runtime


# The children import these by name: module level


def sibling(said: Chan[str]) -> None:
    """Say that it runs, and that it was told to stop."""
    said.send("sibling up", timeout=DUE)
    if this_task().stop.wait(DUE):
        said.send("sibling stopped", timeout=DUE)


def member(said: Chan[str], target: Target, nested: bool, stays: bool) -> None:
    """Spawn sibling() through this_task(), in a scope of its own if *nested*,
    and end; at its stop if it *stays*."""
    me = this_task()
    scope = Scope(me) if nested else None
    me.spawn(sibling, said, name="sibling", target=target, scope=scope)
    if stays:
        me.stop.wait(DUE)


def stays(first: Target, second: Target, nested: bool) -> bool:
    """Whether the sibling would end with its member's process."""
    return first is ISOLATED and (nested or second is LOCAL)


def spawned(said: Chan[str], first: Target, second: Target, nested: bool) -> Scope:
    """A Scope of this task, its member run on *first*, a sibling on *second*:
    the sibling runs, and the member has ended, unless it stays."""
    scope: Scope[Task] = Scope(this_task())
    stay = stays(first, second, nested)
    call = (member, said, second, nested, stay)
    task = scope.spawn(*call, name="member", target=first)
    if not stay:
        task.wait(DUE)
    assert said.recv(timeout=DUE) == "sibling up"
    return scope


def names(scope: Scope) -> list[str | None]:
    return [task.name for task in scope.tasks]


def cancels(
    said: Chan[str], first: Target, second: Target, nested: bool
) -> tuple[list[str | None], bool, list[str | None]]:
    """What the scope lists, whether its join() ends, and what it lists then."""
    scope = spawned(said, first, second, nested)
    listed = names(scope)
    joined = scope.cancel(DUE).join(DUE)
    return listed, joined, names(scope)


def kills(said: Chan[str], first: Target, second: Target) -> tuple[bool, bool]:
    """Whether the scope ends once killed, and the sibling still runs then."""
    scope = spawned(said, first, second, False)
    task = scope.tasks[-1]
    assert task.name == "sibling"
    return scope.kill().join(DUE), task.alive()


def waits(
    said: Chan[str], up: Chan[None], first: Target, second: Target, nested: bool
) -> bool:
    """Keep the scope until this task's own stop, then join it: the owner's
    cancel is what stops the sibling."""
    scope = spawned(said, first, second, nested)
    up.send(None, timeout=DUE)
    this_task().stop.wait(DUE)
    return scope.join(DUE)


def says_done(said: Chan[str]) -> None:
    said.send("done", timeout=DUE)


def passes_on(said: Chan[str]) -> None:
    """Spawn says_done() as a job, and end."""
    this_task().spawn(says_done, said, target=SCHED)


def joins(said: Chan[str]) -> tuple[bool, int]:
    """Join a scope whose member spawned a job that has no slot yet; what was
    said by then."""
    scope = Scope(this_task())
    scope.spawn(passes_on, said, target=SCHED)
    return scope.join(DUE), len(said)


def leaves(said: Chan[str], first: Target, second: Target) -> None:
    """End with the scope still holding the sibling."""
    spawned(said, first, second, False)


class Kept(Task):
    """The class of a scope's tasks."""

    note = "unset"


def chain(said: Chan[str], targets: list[Target]) -> None:
    """Spawn the next of the chain on the first of *targets*, and end; the
    last is sibling()."""
    target, *rest = targets
    call = (chain, said, rest) if rest else (sibling, said)
    this_task().spawn(*call, name="next", target=target)


def chains(said: Chan[str], targets: list[Target]) -> tuple[list[str | None], bool]:
    """What the scope lists once only the last of the chain runs, and whether
    its join() ends."""
    scope = Scope(this_task())
    scope.spawn(chain, said, targets[1:], target=targets[0])
    assert said.recv(timeout=DUE) == "sibling up"
    # Each but the last ends by itself
    while len(tasks := scope.tasks) > 1:
        assert tasks[0].join(DUE)
    return names(scope), scope.cancel(DUE).join(DUE)


def describes(said: Chan[str]) -> tuple[str, str, bool, str]:
    """The scope's object of the sibling: its class, its field, whether the
    scope finds it by id, and what its wait() raises."""
    scope = Scope(this_task(), task_type=Kept)
    scope.spawn(member, said, ISOLATED, False, False, target=ISOLATED).wait(DUE)
    assert said.recv(timeout=DUE) == "sibling up"
    (task,) = scope.tasks
    found = scope.task(task.id) is task
    assert scope.cancel(DUE).join(DUE)
    try:
        task.wait(0)
    except RuntimeError as e:
        return type(task).__name__, task.note, found, type(e).__name__
    return type(task).__name__, task.note, found, "nothing"


def late_member(said: Chan[str], go: Chan[None]) -> None:
    """Told to stop, spawn sibling() all the same."""
    said.send("member up", timeout=DUE)
    this_task().stop.wait(DUE)
    go.recv(timeout=DUE)
    this_task().spawn(sibling, said, target=ISOLATED)


def cancels_first(said: Chan[str], go: Chan[None]) -> bool:
    """Whether a scope cancelled before its member spawns ends."""
    scope = Scope(this_task())
    scope.spawn(late_member, said, go, target=ISOLATED)
    assert said.recv(timeout=DUE) == "member up"
    scope.cancel(DUE)
    go.send(None, timeout=DUE)
    return scope.join(DUE)


def stall_main_link() -> None:
    """Hold what the main process sends this worker, from the first Added on,
    until the job that one names is looked up here: it starts before that."""
    endpoint, controls = _Child.endpoint, _Child.controls
    runtime: Any = this_task()._binding
    assert endpoint is not None and controls is not None
    hold_added, binding_of = controls.on_added, runtime.binding_of

    def hold(added: Added) -> None:
        def look_up(task_id: int) -> Any:
            found = binding_of(task_id)
            if task_id == added.key and runtime.binding_of is look_up:
                runtime.binding_of = binding_of
                endpoint._io.call_soon(endpoint.resume)
            return found

        controls.on_added, runtime.binding_of = hold_added, look_up
        endpoint._held = deque([Control(added)])  # as behind an Await

    controls.on_added = hold


async def async_job(said: Chan[str]) -> None:
    """Spawn sibling() here, and end."""
    this_task().spawn(sibling, said, name="sibling", target=LOCAL)


def job(said: Chan[str]) -> None:
    """async_job(), as a plain function."""
    this_task().spawn(sibling, said, name="sibling", target=LOCAL)


def spawns_job(said: Chan[str], is_async: bool) -> None:
    """Spawn a job, back in the one worker, and end."""
    this_task().spawn(async_job if is_async else job, said, name="job", target=SCHED)


def outruns(said: Chan[str], is_async: bool) -> tuple[list[str | None], bool, bool]:
    """What the scope lists once only the sibling runs, whether its join() ends
    then, and once cancelled; the job started before this worker was told."""
    stall_main_link()
    scope = Scope(this_task())
    scope.spawn(spawns_job, said, is_async, name="member", target=ISOLATED)
    assert said.recv(timeout=DUE) == "sibling up"
    while others := [task for task in scope.tasks if task.name != "sibling"]:
        assert others[0].join(DUE)
    listed, early = names(scope), scope.join(0)
    return listed, early, scope.cancel(DUE).join(DUE)


@pytest.mark.parametrize("is_async", [False, True])
def test_a_job_that_starts_before_its_scope_is_told_of_it_is_in_it(
    is_async: bool,
) -> None:
    """With the Scheduler in a process of its own, a job and what the main
    process says of it come on two links."""
    said: Chan[str] = Chan(None)
    with Runtime(
        quiet_lg(),
        local_config(),
        spawner=lambda rt: Scheduler(rt, ONE_WORKER, kind=TaskKind.PROCESS),
    ) as rt:
        task = rt.spawn(outruns, said, is_async, target=SCHED)
        assert task.wait(DUE) == (["sibling"], False, True)
        assert said.recv(timeout=0) == "sibling stopped"


@pytest.mark.parametrize("owner", [ISOLATED, SCHED])
@pytest.mark.parametrize(
    "targets",
    [
        [ISOLATED, SCHED, SCHED],
        [ISOLATED, SCHED, LOCAL],
        [SCHED, ISOLATED, SCHED, ISOLATED],
        [ISOLATED, ISOLATED, SCHED, SCHED],
    ],
    ids=lambda targets: "-".join(target.value for target in targets),
)
def test_a_sibling_spawned_by_a_sibling_is_in_the_scope(
    rt: Runtime, owner: Target, targets: list[Target]
) -> None:
    """The scope's process finds each by the one that spawned it, a job back
    in the owner's worker included."""
    said: Chan[str] = Chan(None)
    task = rt.spawn(chains, said, targets, target=owner)
    assert task.wait(DUE) == (["next"], True)
    assert said.recv(timeout=0) == "sibling stopped"


def test_the_scopes_object_of_a_sibling_is_of_its_class_without_its_outcome(
    rt: Runtime,
) -> None:
    said: Chan[str] = Chan(None)
    task = rt.spawn(describes, said, target=ISOLATED)
    assert task.wait(DUE) == ("Kept", "unset", True, "RuntimeError")


def test_one_spawned_once_the_scope_is_cancelled_is_waited_for(rt: Runtime) -> None:
    said: Chan[str] = Chan(None)
    go: Chan[None] = Chan(None)
    assert rt.spawn(cancels_first, said, go, target=ISOLATED).wait(DUE) is True


@pytest.mark.parametrize("owner", [ISOLATED, SCHED])
@pytest.mark.parametrize(("first", "second"), PAIRS)
class TestWhatAMemberSpawns:
    @pytest.mark.parametrize("nested", [False, True])
    def test_is_listed_stopped_and_waited_for(
        self, rt: Runtime, owner: Target, first: Target, second: Target, nested: bool
    ) -> None:
        said: Chan[str] = Chan(None)
        task = rt.spawn(cancels, said, first, second, nested, target=owner)
        listed = ["member"] * stays(first, second, nested) + ["sibling"]
        assert task.wait(DUE) == (listed, True, [])
        # Said before the join() returned: the sibling's send() waits
        assert said.recv(timeout=0) == "sibling stopped"

    def test_is_killed_with_the_scope(
        self, rt: Runtime, owner: Target, first: Target, second: Target
    ) -> None:
        said: Chan[str] = Chan(None)
        task = rt.spawn(kills, said, first, second, target=owner)
        assert task.wait(DUE) == (True, False)

    @pytest.mark.parametrize("nested", [False, True])
    def test_is_stopped_by_the_owners_cancel(
        self, rt: Runtime, owner: Target, first: Target, second: Target, nested: bool
    ) -> None:
        said: Chan[str] = Chan(None)
        up: Chan[None] = Chan(None)
        task = rt.spawn(waits, said, up, first, second, nested, target=owner)
        up.recv(timeout=DUE)
        assert task.cancel(DUE).wait(DUE) is True
        assert said.recv(timeout=0) == "sibling stopped"


@pytest.mark.parametrize(("first", "second"), PAIRS)
def test_what_a_member_spawned_stops_as_the_scopes_process_ends(
    rt: Runtime, first: Target, second: Target
) -> None:
    """As every task of a scope made there does."""
    said: Chan[str] = Chan(None)
    rt.spawn(leaves, said, first, second, target=ISOLATED).wait(DUE)
    assert said.recv(timeout=DUE) == "sibling stopped"


def test_a_job_joining_its_scope_leaves_its_slot_to_what_a_member_spawned() -> None:
    """The one slot there is: the join() would wait for good otherwise."""
    one_slot = SchedulerPolicy(min_workers=1, max_workers=1, sync_slots=1)
    said: Chan[str] = Chan(None)
    with Runtime(
        quiet_lg(), local_config(), spawner=lambda rt: Scheduler(rt, one_slot)
    ) as rt:
        assert rt.spawn(joins, said, target=SCHED).wait(DUE) == (True, 1)
