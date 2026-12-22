# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A cancel's timeout: what each task it reaches is given, a level down per
owner, and the kill of one still running at its deadline."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    Flat,
    Pool,
    Reduced,
    Runtime,
    Scope,
    StoppedError,
    Task,
    this_task,
)
from appinfra.runtime.chan.io import Timer
from appinfra.runtime.core.base import _Runtime
from appinfra.runtime.core.task import TaskContext, _Task
from appinfra.runtime.timeout import TimeoutPolicy
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# The config's kill_timeout: what a cancel given none of its own carries
KILL = 1.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config(stop_timeout=3.0, kill_timeout=KILL))
    runtime.start()
    yield runtime
    runtime.cancel().join()


def nest(spawned: Chan[Task], depth: int) -> bool:
    """Spawn this again in a scope this task owns, *depth* levels down, each
    sent on *spawned*; then wait for the task's stop."""
    if depth > 1:
        me = this_task()
        spawned.send(me.spawn(nest, spawned, depth - 1, scope=Scope(me)))
    return this_task().stop.wait(DUE)


def a_chain(rt: Runtime, depth: int) -> list[Task]:
    """*depth* tasks, each the owner of the scope the next is in, waiting."""
    spawned: Chan[Task] = Chan(None)
    tasks = [rt.spawn(nest, spawned, depth)]
    tasks.extend(spawned.recv(DUE) for _ in range(depth - 1))
    return tasks


def stubborn(entered: threading.Event, release: threading.Event) -> str:
    """Signal *entered*, then wait for *release*, deaf to the task's stop."""
    entered.set()
    release.wait(DUE)
    return "released"


def ended_on_its_stop(task: Task) -> bool:
    """True once *task* has ended on its stop: its call returned True, or the
    stop came before the call began, which then never did."""
    try:
        return task.wait(DUE) is True
    except StoppedError:
        return True


def test_each_level_down_gets_its_share(rt: Runtime) -> None:
    tasks = a_chain(rt, 3)
    tasks[0].cancel(Reduced(10.0))
    assert all(ended_on_its_stop(task) for task in tasks)
    given = [task._t.cancelled for task in tasks]  # Private
    assert [type(p) for p in given] == [Reduced, Reduced, Reduced]
    # A level's timeout and kill_timeout together are 0.7 of its owner's
    # timeout, split 10:1 as the owner's are: 7/11 of each
    step = 0.7 * 10.0 / (10.0 + KILL)
    timeouts = [p.timeout for p in given if p is not None]
    assert timeouts == pytest.approx([10.0, 10.0 * step, 10.0 * step**2])
    kills = [p.kill_timeout for p in given if p is not None]
    assert kills == pytest.approx([KILL, KILL * step, KILL * step**2])
    deadlines = [task._t.deadline for task in tasks]  # Private
    assert deadlines[0] - deadlines[1] == pytest.approx(10.0 * (1 - step))
    assert deadlines[0] - deadlines[2] == pytest.approx(10.0 * (1 - step**2))


def test_a_flat_policy_gives_every_level_the_same(rt: Runtime) -> None:
    tasks = a_chain(rt, 3)
    tasks[0].cancel(Flat(2.0))
    assert all(ended_on_its_stop(task) for task in tasks)
    flat = Flat(2.0, kill_timeout=KILL)
    assert {task._t.cancelled for task in tasks} == {flat}  # Private


def test_seconds_and_none_are_reduced(rt: Runtime) -> None:
    given, default = a_chain(rt, 1)[0], a_chain(rt, 1)[0]
    given.cancel(2.0)
    default.cancel()
    assert given._t.cancelled == Reduced(2.0, kill_timeout=KILL)  # Private
    # The config's stop_timeout; either way with its kill_timeout
    assert default._t.cancelled == Reduced(3.0, kill_timeout=KILL)


def test_seconds_and_none_take_the_configs_share() -> None:
    config = local_config(stop_timeout=3.0, stop_share=0.5, kill_timeout=KILL)
    with Runtime(quiet_lg(), config) as rt:
        given, default = a_chain(rt, 1)[0], a_chain(rt, 1)[0]
        given.cancel(2.0)
        default.cancel()
        assert given._t.cancelled == Reduced(2.0, 0.5, kill_timeout=KILL)  # Private
        assert default._t.cancelled == Reduced(3.0, 0.5, kill_timeout=KILL)


def test_one_still_running_at_its_deadline_is_killed(rt: Runtime) -> None:
    """A thread, which nothing ends, is lost by the kill."""
    entered, release = threading.Event(), threading.Event()
    task = rt.spawn(stubborn, entered, release)
    try:
        assert entered.wait(DUE)
        assert task.cancel(0).join(DUE)
        assert task.lost
    finally:
        release.set()


def test_no_deadline_never_kills(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()
    task = rt.spawn(stubborn, entered, release)
    assert entered.wait(DUE)
    task.cancel(math.inf)
    assert task._t.deadline == math.inf  # Private: no timer was set
    release.set()
    assert task.wait(DUE) == "released"


def test_the_earliest_deadline_holds(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()
    task = rt.spawn(stubborn, entered, release)
    try:
        assert entered.wait(DUE)
        task.cancel(100.0)
        first = task._t.deadline  # Private
        task.cancel(1000.0)
        assert task._t.deadline == first
        # The first kept
        assert task._t.cancelled == Reduced(100.0, kill_timeout=KILL)
        task.cancel(0)
        assert task.join(DUE) and task.lost
    finally:
        release.set()


def test_cancels_with_one_timeout_arm_one_timer(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each a later deadline than the one armed: none wakes rt-io again."""
    entered, release = threading.Event(), threading.Event()
    tasks = [rt.spawn(stubborn, entered, release) for _ in range(20)]
    io = rt._io  # Private
    assert io is not None
    armed: list[float] = []
    call_at = io.call_at

    def counted(at: float, fn: Callable[[], None]) -> Timer:
        armed.append(at)
        return call_at(at, fn)

    monkeypatch.setattr(io, "call_at", counted)
    try:
        for task in tasks:
            task.cancel(100.0)
        assert len(armed) == 1
    finally:
        release.set()
    assert all(task.join(DUE) for task in tasks)


def test_a_spawn_racing_its_owners_cancel_is_reached(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task held in a scope of the owner as the owner's cancel begins: the
    cancel reaches it, or its spawn sees the cancel."""
    contexts: Chan[TaskContext] = Chan(1)

    def owner() -> bool:
        contexts.send(this_task())
        return this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    context = contexts.recv(DUE)
    spawned: list[Task] = []
    cancel_one = _Runtime._cancel_one

    def spawn_first(self: _Runtime, t: _Task, policy: TimeoutPolicy) -> bool:
        if not spawned:  # another thread's spawn, as the cancel begins
            spawned.append(rt.spawn(nest, Chan(None), 1, scope=Scope(context)))
        return cancel_one(self, t, policy)

    monkeypatch.setattr(_Runtime, "_cancel_one", spawn_first)  # Private
    owning.cancel()
    assert owning.wait(DUE) is True
    assert ended_on_its_stop(spawned[0])


def test_an_interrupt_in_a_cancel_leaves_none_beneath_uncancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interrupt is raised once every task reached is cancelled."""
    spawned: Chan[Task] = Chan(None)

    def owner() -> bool:
        scope = Scope(this_task())
        for _ in range(2):
            spawned.send(rt.spawn(nest, Chan(None), 1, scope=scope))
        return this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    tasks = [spawned.recv(DUE) for _ in range(2)]
    cancel = _Runtime._cancel

    def interrupted(self: _Runtime, t: _Task) -> None:
        if t is owning._t:  # Private
            raise KeyboardInterrupt
        cancel(self, t)

    monkeypatch.setattr(_Runtime, "_cancel", interrupted)  # Private
    try:
        with pytest.raises(KeyboardInterrupt):
            owning.cancel(math.inf)
        assert all(ended_on_its_stop(task) for task in tasks)
    finally:
        monkeypatch.undo()
        owning.cancel(0)
    assert owning.join(DUE)


def test_a_pending_task_a_cancel_reached_is_never_called(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's slot, freed as its cancel runs, ends the owner's pending
    task without its call: the cancel reached that task first."""
    called = threading.Event()
    spawned: Chan[Task] = Chan(1)
    pool = Pool(rt, 1)

    def owner() -> bool:
        spawned.send(pool.spawn(called.set, scope=Scope(this_task())))
        return this_task().stop.wait(DUE)

    owning = pool.spawn(owner)
    pending = spawned.recv(DUE)
    cancel = _Runtime._cancel

    def slot_passed_first(self: _Runtime, t: _Task) -> None:
        cancel(self, t)
        if t is owning._t:  # Private: before the pending task's own cancel
            assert wait_until(lambda: pending._t.id not in self._pending, DUE)

    monkeypatch.setattr(_Runtime, "_cancel", slot_passed_first)  # Private
    owning.cancel()
    with pytest.raises(StoppedError):
        pending.wait(DUE)
    assert not called.is_set()


def held_outside_its_tree(rt: Runtime, scope: Scope) -> Task:
    """nest(), held by *scope* as it is, spawned on *rt* outside its tree."""

    def spawn(name: str | None) -> Task:
        return rt.spawn(nest, Chan(None), 1, name=name)

    return scope._hold(spawn, None)  # Private


def test_an_interrupt_in_a_scopes_cancel_leaves_none_uncancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks the tree does not hold too: the interrupt is raised once each
    is cancelled."""
    scope = Scope(rt)
    first, second = (held_outside_its_tree(rt, scope) for _ in range(2))
    cancel = Task.cancel

    def interrupted(self: Task, timeout: Any = None) -> Task:
        if self is second:  # the latest: cancelled first
            raise KeyboardInterrupt
        return cancel(self, timeout)

    monkeypatch.setattr(Task, "cancel", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            scope.cancel()
        assert ended_on_its_stop(first)
    finally:
        monkeypatch.undo()
        second.cancel(0)
    assert second.join(DUE)


def test_an_interrupt_in_a_scopes_cancel_of_its_tree_leaves_none_uncancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tasks the tree holds too: one whose cancel raises still lets the
    cancel reach those the tree does not hold."""
    scope = Scope(rt)
    in_tree = rt.spawn(nest, Chan(None), 1, scope=scope)
    outside = held_outside_its_tree(rt, scope)
    cancel = _Runtime._cancel

    def interrupted(self: _Runtime, t: Any) -> None:
        if t is in_tree._t:  # Private
            raise KeyboardInterrupt
        cancel(self, t)

    monkeypatch.setattr(_Runtime, "_cancel", interrupted)  # Private
    try:
        with pytest.raises(KeyboardInterrupt):
            scope.cancel()
        assert ended_on_its_stop(outside)
    finally:
        monkeypatch.undo()
        in_tree.cancel(0)
    assert in_tree.join(DUE)


def test_a_kill_of_an_ended_owner_kills_its_tasks(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()

    def owner() -> Task:
        return rt.spawn(stubborn, entered, release, scope=Scope(this_task()))

    owning = rt.spawn(owner)
    try:
        task = owning.wait(DUE)
        assert entered.wait(DUE)
        owning.kill()
        assert task.join(DUE) and task.lost
        assert not owning.lost  # it had ended: the kill reached only its tasks
    finally:
        release.set()


def test_a_scopes_cancel_gives_its_tasks_the_timeout_itself(rt: Runtime) -> None:
    """A scope is no level: its tasks get the policy as given, and what they
    own gets its next()."""
    scope = Scope(rt)
    spawned: Chan[Task] = Chan(None)
    first = rt.spawn(nest, spawned, 2, scope=scope)
    owned = spawned.recv(DUE)
    assert scope.alive()
    assert scope.cancel(Reduced(10.0)).join(DUE)
    given = Reduced(10.0, kill_timeout=KILL)
    assert first._t.cancelled == given  # Private
    assert owned._t.cancelled == given.next()  # Private
    assert not scope.alive()


def test_a_task_held_after_a_scopes_cancel_gets_its_timeout(rt: Runtime) -> None:
    scope = Scope(rt)
    scope.cancel(Flat(2.0))

    def running(name: str | None) -> Task:
        return rt.spawn(nest, Chan(None), 1, name=name)

    late = scope._hold(running, None, running=True)  # Private: held running
    assert ended_on_its_stop(late)
    assert late._t.cancelled == Flat(2.0, kill_timeout=KILL)  # Private


def test_leaving_the_block_keeps_a_cancel_given_in_it(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A longer timeout than the config's stop_timeout holds past the exit."""
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(Scope, "join", lambda self, timeout=None: True)  # no wait
    try:
        with Scope(rt) as scope:
            task = rt.spawn(stubborn, entered, release, scope=scope)
            assert entered.wait(DUE)
            scope.cancel(Flat(100.0))
            given = task._t.deadline  # Private
        assert task._t.deadline == given
    finally:
        release.set()
    assert task.join(DUE)


def test_leaving_the_block_keeps_the_owners_cancel(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exit of a scope its owner's cancel reached gives no shorter one."""
    entered, release = threading.Event(), threading.Event()
    spawned: Chan[Task] = Chan(1)
    monkeypatch.setattr(Scope, "join", lambda self, timeout=None: True)  # no wait

    def owner() -> float:
        with Scope(this_task()) as scope:
            task = rt.spawn(stubborn, entered, release, scope=scope)
            spawned.send(task)
            this_task().stop.wait(DUE)
        return task._t.deadline  # Private

    owning = rt.spawn(owner)
    try:
        task = spawned.recv(DUE)
        assert entered.wait(DUE)
        before = time.monotonic()
        owning.cancel(Flat(100.0))
        assert owning.wait(DUE) >= before + 100.0
    finally:
        release.set()
    assert task.join(DUE)


def test_a_spawn_racing_the_last_task_of_an_ended_owner_is_cancelled(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner is let go between the scope's check and the spawn: the task
    is cancelled, as one racing a cancel."""
    entered, release = threading.Event(), threading.Event()

    def owner() -> Scope:
        scope = Scope(this_task())
        rt.spawn(stubborn, entered, release, scope=scope)
        return scope

    owning = rt.spawn(owner)
    scope = owning.wait(DUE)
    assert entered.wait(DUE)
    check_open = Scope._check_open

    def then_let_go(self: Scope) -> None:
        check_open(self)  # passes: the ended owner still holds the scope
        release.set()  # its last task ends
        assert wait_until(lambda: owning._t.held_in is None, DUE)  # Private

    monkeypatch.setattr(Scope, "_check_open", then_let_go)  # Private
    late = rt.spawn(nest, Chan(None), 1, scope=scope)
    assert ended_on_its_stop(late)


def test_a_scope_refusing_a_timeout_is_left_as_it_was(rt: Runtime) -> None:
    scope = Scope(rt)
    first = rt.spawn(nest, Chan(None), 1, scope=scope)
    with pytest.raises(ValueError, match="0 or more"):
        scope.cancel(-1.0)
    second = rt.spawn(nest, Chan(None), 1, scope=scope)  # still takes tasks
    assert scope.cancel().join(DUE)
    assert ended_on_its_stop(first) and ended_on_its_stop(second)


def test_a_scopes_kill_kills_every_task(rt: Runtime) -> None:
    entered, release = [threading.Event(), threading.Event()], threading.Event()
    scope = Scope(rt)
    tasks = [rt.spawn(stubborn, each, release, scope=scope) for each in entered]
    try:
        assert all(each.wait(DUE) for each in entered)  # each call has begun
        assert scope.kill() is scope
        assert all(task.lost for task in tasks)  # threads: lost at once
        assert not scope.alive()
        with pytest.raises(StoppedError, match="scope was cancelled"):
            rt.spawn(nest, Chan(None), 1, scope=scope)
    finally:
        release.set()


def test_a_scopes_ajoin_waits_on_the_loop(rt: Runtime) -> None:
    scope = Scope(rt)
    task = rt.spawn(nest, Chan(None), 1, scope=scope)

    async def joins() -> bool:
        return await scope.cancel().ajoin(DUE)

    assert rt.spawn(joins).wait(DUE) is True
    assert ended_on_its_stop(task)


def test_a_scope_a_cancel_reached_takes_no_more_tasks(rt: Runtime) -> None:
    scopes: Chan[Scope] = Chan(1)

    def owner() -> None:
        scope = Scope(this_task())
        rt.spawn(nest, Chan(None), 1, scope=scope)
        scopes.send(scope)
        this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    scope = scopes.recv(DUE)
    owning.cancel().join(DUE)
    with pytest.raises(StoppedError, match="scope was cancelled"):
        rt.spawn(nest, Chan(None), 1, scope=scope)
    with pytest.raises(StoppedError, match="scope was cancelled"):
        rt.spawn(nest, Chan(None), 1, scope=Scope(scope))  # nested in it
