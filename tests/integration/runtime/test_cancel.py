# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A cancel's timeout: what each task it reaches is given, a level down per
owner, and the kill of one still running at its deadline."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterator

import pytest

from appinfra.runtime import (
    Chan,
    Flat,
    Reduced,
    Runtime,
    Scope,
    StoppedError,
    Task,
    this_task,
)
from appinfra.runtime.chan.io import Timer
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config(stop_timeout=3.0))
    runtime.start()
    yield runtime
    runtime.shutdown()


def nest(spawned: Chan[Task], depth: int) -> bool:
    """Spawn this again in a scope this task owns, *depth* levels down, each
    sent on *spawned*; then wait for the task's stop."""
    if depth > 1:
        spawned.send(Scope(this_task()).spawn(nest, spawned, depth - 1))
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


def test_each_level_down_gets_its_share(rt: Runtime) -> None:
    tasks = a_chain(rt, 3)
    tasks[0].cancel(Reduced(10.0))
    assert [task.wait(DUE) for task in tasks] == [True, True, True]
    given = [task._t.cancelled for task in tasks]  # Private
    assert [type(p) for p in given] == [Reduced, Reduced, Reduced]
    timeouts = [p.timeout for p in given if p is not None]
    assert timeouts == pytest.approx([10.0, 7.0, 4.9])
    deadlines = [task._t.deadline for task in tasks]  # Private
    assert deadlines[0] - deadlines[1] == pytest.approx(3.0)
    assert deadlines[0] - deadlines[2] == pytest.approx(5.1)


def test_a_flat_policy_gives_every_level_the_same(rt: Runtime) -> None:
    tasks = a_chain(rt, 3)
    tasks[0].cancel(Flat(2.0))
    assert [task.wait(DUE) for task in tasks] == [True, True, True]
    assert {task._t.cancelled for task in tasks} == {Flat(2.0)}  # Private


def test_seconds_and_none_are_reduced(rt: Runtime) -> None:
    given, default = a_chain(rt, 1)[0], a_chain(rt, 1)[0]
    given.cancel(2.0)
    default.cancel()
    assert given._t.cancelled == Reduced(2.0)  # Private
    assert default._t.cancelled == Reduced(3.0)  # the config's stop_timeout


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
        assert task._t.cancelled == Reduced(100.0)  # the first kept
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


def test_a_kill_of_an_ended_owner_kills_its_tasks(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()

    def owner() -> Task:
        return Scope(this_task()).spawn(stubborn, entered, release)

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
    first = scope.spawn(nest, spawned, 2)
    owned = spawned.recv(DUE)
    assert scope.alive()
    assert scope.cancel(Reduced(10.0)).join(DUE)
    assert first._t.cancelled == Reduced(10.0)  # Private
    assert owned._t.cancelled == Reduced(7.0)  # Private
    assert not scope.alive()


def test_a_task_held_after_a_scopes_cancel_gets_its_timeout(rt: Runtime) -> None:
    scope = Scope(rt)
    scope.cancel(Flat(2.0))

    def running(name: str | None) -> Task:
        return rt.spawn(nest, Chan(None), 1, name=name)

    late = scope._hold(running, None, running=True)  # Private: held running
    assert late.wait(DUE) is True
    assert late._t.cancelled == Flat(2.0)  # Private


def test_a_scopes_kill_kills_every_task(rt: Runtime) -> None:
    entered, release = threading.Event(), threading.Event()
    scope = Scope(rt)
    tasks = [scope.spawn(stubborn, entered, release) for _ in range(2)]
    try:
        assert entered.wait(DUE)
        assert scope.kill() is scope
        assert all(task.lost for task in tasks)  # threads: lost at once
        assert not scope.alive()
        with pytest.raises(StoppedError, match="scope was cancelled"):
            scope.spawn(nest, Chan(None), 1)
    finally:
        release.set()


def test_a_scopes_ajoin_waits_on_the_loop(rt: Runtime) -> None:
    scope = Scope(rt)
    task = scope.spawn(nest, Chan(None), 1)

    async def joins() -> bool:
        return await scope.cancel().ajoin(DUE)

    assert rt.spawn(joins).wait(DUE) is True
    assert task.wait(0) is True


def test_a_scope_a_cancel_reached_takes_no_more_tasks(rt: Runtime) -> None:
    scopes: Chan[Scope] = Chan(1)

    def owner() -> None:
        scope = Scope(this_task())
        scope.spawn(nest, Chan(None), 1)
        scopes.send(scope)
        this_task().stop.wait(DUE)

    owning = rt.spawn(owner)
    scope = scopes.recv(DUE)
    owning.cancel().join(DUE)
    with pytest.raises(StoppedError, match="scope was cancelled"):
        scope.spawn(nest, Chan(None), 1)
    with pytest.raises(StoppedError, match="scope was cancelled"):
        Scope(scope).spawn(nest, Chan(None), 1)  # nested on it
