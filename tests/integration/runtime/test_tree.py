# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's tree of tasks: where a task and a scope are held, and that a
walk of it reaches every task still running, whatever spawned it."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from unittest import mock

import pytest

from appinfra.runtime import Pool, Runtime, RuntimeFailedError, Scope, Task, this_task
from appinfra.runtime.core.task import _Task
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    runtime.shutdown()


@pytest.fixture
def drifting() -> Iterator[Runtime]:
    """A runtime a test makes drift: shut down whatever the test left, the
    drift it reports and a failure included."""
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    with contextlib.suppress(AssertionError, RuntimeFailedError):
        runtime.shutdown(DUE)


def _walked(rt: Runtime) -> list[_Task]:
    """What a walk of *rt*'s tree reaches, checked against its tasks by id."""
    with rt._lock:  # Private
        walked, tasks = rt._node.walk(), list(rt._tasks.values())
    assert len(walked) == len(set(walked)), "a task reached twice"
    assert set(walked) == set(tasks)
    return walked


def _hold_until(release: threading.Event) -> None:
    release.wait(DUE)


def test_a_task_spawned_on_the_runtime_is_among_its_own(rt: Runtime) -> None:
    release = threading.Event()
    task = rt.spawn(_hold_until, release)
    assert rt._node.tasks == {task.id: task._t}
    assert _walked(rt) == [task._t]
    release.set()
    task.wait(DUE)
    assert rt._node.empty() and _walked(rt) == []


def test_a_scope_on_the_runtime_holds_its_tasks_and_is_let_go(rt: Runtime) -> None:
    release = threading.Event()
    scope = Scope(rt)
    tasks = [scope.spawn(_hold_until, release) for _ in range(3)]
    assert not rt._node.tasks
    assert list(rt._node.scopes) == [scope]
    assert list(scope._node.tasks) == [t.id for t in tasks]
    assert _walked(rt) == [t._t for t in tasks]
    release.set()
    assert scope.cancel().join(DUE)
    assert rt._node.empty() and scope._node.held_by is None


def test_a_scope_of_a_task_is_held_by_that_task(rt: Runtime) -> None:
    release, spawned = threading.Event(), threading.Event()
    inner: list[Task] = []

    def owner() -> None:
        with Scope(this_task()) as scope:
            inner.append(scope.spawn(_hold_until, release))
            spawned.set()

    task = rt.spawn(owner)
    assert spawned.wait(DUE)
    assert list(rt._node.tasks) == [task.id] and not rt._node.scopes
    assert task._t.scopes is not None and len(task._t.scopes) == 1
    assert _walked(rt) == [task._t, inner[0]._t]
    release.set()
    task.wait(DUE)
    assert rt._node.empty()


def test_a_task_spawned_through_this_task_is_a_peer_in_its_scope(rt: Runtime) -> None:
    release, spawned = threading.Event(), threading.Event()
    peers: list[Task] = []

    def first() -> None:
        peers.append(this_task().spawn(_hold_until, release))
        spawned.set()
        release.wait(DUE)

    scope = Scope(rt)
    task = scope.spawn(first)
    assert spawned.wait(DUE)
    assert list(scope._node.tasks) == [task.id, peers[0].id]
    assert task._t.scopes is None
    _walked(rt)
    release.set()
    assert scope.cancel().join(DUE)


def test_a_scope_outlives_the_task_that_owns_it(rt: Runtime) -> None:
    release = threading.Event()
    left: list[Task] = []

    def owner() -> None:
        left.append(Scope(this_task()).spawn(_hold_until, release))

    task = rt.spawn(owner)
    task.wait(DUE)
    # Its end cancels what it left; until that ends, the tree still reaches it
    with rt._lock:  # Private: one snapshot of both
        held = rt._tasks.get(left[0].id) is left[0]._t
        assert (left[0]._t in rt._node.walk()) is held
    release.set()
    assert left[0].join(DUE)
    assert rt._node.empty()


def test_a_nested_scope_is_held_among_its_outer_scope(rt: Runtime) -> None:
    release = threading.Event()
    outer = Scope(rt)
    inner = Scope(Pool(outer, 2))
    task = inner.spawn(_hold_until, release)
    assert list(rt._node.scopes) == [outer]
    assert list(outer._node.scopes) == [inner] and not outer._node.tasks
    assert list(inner._node.tasks) == [task.id]
    assert outer.task(task.id) is not None  # looked up there, as before
    assert _walked(rt) == [task._t]
    release.set()
    assert outer.cancel().join(DUE)
    assert rt._node.empty()


def test_a_scope_takes_no_task_of_another_runtime(rt: Runtime) -> None:
    release = threading.Event()
    scope = Scope(rt)
    task = scope.spawn(_hold_until, release)
    with Runtime(rt.lg, local_config()) as other:
        with pytest.raises(RuntimeError, match="another runtime"):
            other._spawn_for(scope, _hold_until, (release,), None, None, None, None)
        assert not other._tasks and other._node.empty()  # Private
    assert list(scope._node.tasks) == [task.id]
    release.set()
    assert scope.cancel().join(DUE)


def test_a_sweep_refuses_a_tree_that_misses_a_task(rt: Runtime) -> None:
    release = threading.Event()
    task = rt.spawn(_hold_until, release)
    with rt._lock:  # Private: the tree loses the task, the table keeps it
        rt._node.tasks.clear()
    with (
        mock.patch.object(rt, "_lg") as lg,  # Private
        pytest.raises(AssertionError, match="tree"),
    ):
        rt.flush(0)
    lg.error.assert_called_once_with("the tree and the runtime's tasks disagreed")
    with rt._lock:  # the tree as it was, so the fixture's shutdown passes
        rt._node.tasks[task.id] = task._t
        rt._disagreed = False
    release.set()
    task.wait(DUE)


def test_a_sweep_refuses_a_tree_that_reaches_a_task_twice(rt: Runtime) -> None:
    release = threading.Event()
    twice, missed = (rt.spawn(_hold_until, release) for _ in range(2))
    other = Scope(rt)
    with rt._lock:  # Private: the first in two nodes, the second in none
        other._node.tasks[twice.id] = twice._t
        rt._node.scopes[other] = None
        del rt._node.tasks[missed.id]
    with pytest.raises(AssertionError, match="tree"):
        rt.flush(0)
    with rt._lock:  # the tree as it was, so the fixture's shutdown passes
        other._node.tasks.clear()
        del rt._node.scopes[other]
        rt._node.tasks[missed.id] = missed._t
        rt._disagreed = False
    release.set()
    assert twice.join(DUE) and missed.join(DUE)


def _until_stopped(entered: threading.Event, told: list[bool]) -> None:
    entered.set()  # a stop before this would skip the call, and leave told empty
    told.append(this_task().stop.wait(DUE))  # False: never told


def _spawn_entered(runtime: Runtime, told: list[bool]) -> Task:
    """_until_stopped(), spawned and waited for until it has entered."""
    entered = threading.Event()
    task = runtime.spawn(_until_stopped, entered, told)
    assert entered.wait(DUE)
    return task


def _lose_from_tree(runtime: Runtime) -> None:
    """Drift: the tree loses its tasks, the runtime's table keeps them."""
    with runtime._lock:  # Private
        runtime._node.tasks.clear()


def test_a_shutdown_stops_what_the_tree_misses_then_refuses_it(
    drifting: Runtime,
) -> None:
    runtime = drifting
    told: list[bool] = []
    task = _spawn_entered(runtime, told)
    _lose_from_tree(runtime)
    with pytest.raises(AssertionError, match="tree"):
        runtime.shutdown(DUE)
    assert task.join(DUE) and told == [True]


def test_a_failure_stops_what_the_tree_misses(drifting: Runtime) -> None:
    runtime = drifting
    told: list[bool] = []
    task = _spawn_entered(runtime, told)
    _lose_from_tree(runtime)
    runtime._fail("rt-io", RuntimeError("died"))  # Private: a runtime thread died
    assert task.join(DUE) and told == [True]
    with pytest.raises(AssertionError, match="tree"):
        runtime.shutdown(DUE)


def test_shutdown_stops_every_task_the_tree_holds() -> None:
    started = threading.Barrier(4)
    tasks: list[Task] = []

    def wait_for_stop() -> None:
        started.wait(DUE)
        this_task().stop.wait(DUE)

    def owner() -> None:
        scope = Scope(this_task())
        tasks.append(scope.spawn(wait_for_stop))
        wait_for_stop()

    with Runtime(quiet_lg(), local_config()) as runtime:
        tasks.append(runtime.spawn(owner))
        tasks.append(Scope(runtime).spawn(wait_for_stop))
        started.wait(DUE)
        assert len(_walked(runtime)) == 3
    assert all(not task.alive() and not task.lost for task in tasks)
