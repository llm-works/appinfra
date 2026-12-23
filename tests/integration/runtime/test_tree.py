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
    runtime.cancel().join()


@pytest.fixture
def drifting() -> Iterator[Runtime]:
    """A runtime a test makes drift: shut down whatever the test left, the
    drift it reports and a failure included."""
    runtime = Runtime(quiet_lg(), local_config())
    runtime.start()
    yield runtime
    with contextlib.suppress(AssertionError, RuntimeFailedError):
        runtime.cancel(DUE).join()


def _walked(rt: Runtime) -> list[_Task]:
    """What a walk of *rt*'s tree reaches, checked against its tasks by id."""
    with rt._lock:  # Private
        walked, tasks = rt._tree._node.walk(), list(rt._tree._tasks.values())
    assert len(walked) == len(set(walked)), "a task reached twice"
    assert set(walked) == set(tasks)
    return walked


def _hold_until(release: threading.Event) -> None:
    release.wait(DUE)


def test_a_task_spawned_on_the_runtime_is_among_its_own(rt: Runtime) -> None:
    release = threading.Event()
    task = rt.spawn(_hold_until, release)
    assert rt._tree._node.tasks == {task.id: task._t}
    assert _walked(rt) == [task._t]
    release.set()
    task.wait(DUE)
    assert rt._tree._node.empty() and _walked(rt) == []


def test_a_scope_of_the_runtime_holds_its_tasks_and_is_let_go(rt: Runtime) -> None:
    release = threading.Event()
    scope = Scope(rt)
    tasks = [rt.spawn(_hold_until, release, scope=scope) for _ in range(3)]
    assert not rt._tree._node.tasks
    assert list(rt._tree._node.scopes) == [scope]
    assert list(scope._node.tasks) == [t.id for t in tasks]
    assert _walked(rt) == [t._t for t in tasks]
    release.set()
    assert scope.cancel().join(DUE)
    assert rt._tree._node.empty() and scope._node.held_by is None


def test_a_scope_of_a_task_is_held_by_that_task(rt: Runtime) -> None:
    release, spawned = threading.Event(), threading.Event()
    inner: list[Task] = []

    def owner() -> None:
        with Scope(this_task()) as scope:
            inner.append(rt.spawn(_hold_until, release, scope=scope))
            spawned.set()

    task = rt.spawn(owner)
    assert spawned.wait(DUE)
    assert list(rt._tree._node.tasks) == [task.id] and not rt._tree._node.scopes
    assert task._t.scopes is not None and len(task._t.scopes) == 1
    assert _walked(rt) == [task._t, inner[0]._t]
    release.set()
    task.wait(DUE)
    assert rt._tree._node.empty()


def test_a_task_spawned_through_this_task_is_a_peer_in_its_scope(rt: Runtime) -> None:
    release, spawned = threading.Event(), threading.Event()
    peers: list[Task] = []

    def first() -> None:
        peers.append(this_task().spawn(_hold_until, release))
        spawned.set()
        release.wait(DUE)

    scope = Scope(rt)
    task = rt.spawn(first, scope=scope)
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
        left.append(rt.spawn(_hold_until, release, scope=Scope(this_task())))

    task = rt.spawn(owner)
    task.wait(DUE)
    # Its end cancels what it left; until that ends, the tree still reaches it
    with rt._lock:  # Private: one snapshot of both
        held = rt._tree._tasks.get(left[0].id) is left[0]._t
        assert (left[0]._t in rt._tree._node.walk()) is held
    release.set()
    assert left[0].join(DUE)
    assert rt._tree._node.empty()


def test_a_nested_scope_is_held_among_its_outer_scope(rt: Runtime) -> None:
    release = threading.Event()
    outer = Scope(rt)
    inner = Scope(outer)
    task = Pool(rt, 2).spawn(_hold_until, release, scope=inner)
    assert list(rt._tree._node.scopes) == [outer]
    assert list(outer._node.scopes) == [inner] and not outer._node.tasks
    assert list(inner._node.tasks) == [task.id]
    assert outer.task(task.id) is not None  # looked up there, as before
    assert _walked(rt) == [task._t]
    release.set()
    assert outer.cancel().join(DUE)
    assert rt._tree._node.empty()


def test_a_scope_takes_no_task_of_another_runtime(rt: Runtime) -> None:
    release = threading.Event()
    scope = Scope(rt)
    task = rt.spawn(_hold_until, release, scope=scope)
    with Runtime(rt.lg, local_config()) as other:
        with pytest.raises(RuntimeError, match="another runtime"):
            other.spawn(_hold_until, release, scope=scope)
        tree = other._tree  # Private
        assert not tree._tasks and tree._node.empty()
    assert list(scope._node.tasks) == [task.id]
    release.set()
    assert scope.cancel().join(DUE)


def test_a_join_refuses_a_tree_that_misses_a_task(rt: Runtime) -> None:
    """Once the task, which the cancel did not reach, is cancelled all the
    same, and the runtime closed: no wait without end for it."""
    release = threading.Event()
    task = rt.spawn(_hold_until, release)
    with rt._lock:  # Private: the tree loses the task, the table keeps it
        rt._tree._node.tasks.clear()
    with (
        mock.patch.object(rt._tree, "_lg") as lg,  # Private
        pytest.raises(AssertionError, match="tree"),
    ):
        rt.cancel(0).join(DUE)
    lg.error.assert_called_once_with("the tree and the runtime's tasks disagreed")
    assert task.lost  # a thread past its cancel's timeout
    release.set()


def test_a_join_refuses_a_tree_that_reaches_a_task_twice(rt: Runtime) -> None:
    release = threading.Event()
    twice, missed = (rt.spawn(_hold_until, release) for _ in range(2))
    other = Scope(rt)
    with rt._lock:  # Private: the first in two nodes, the second in none
        other._node.tasks[twice.id] = twice._t
        rt._tree._node.scopes[other] = None
        del rt._tree._node.tasks[missed.id]
    with pytest.raises(AssertionError, match="tree"):
        rt.cancel(0).join(DUE)
    assert twice.lost and missed.lost
    release.set()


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
        runtime._tree._node.tasks.clear()


def test_a_shutdown_stops_what_the_tree_misses_then_refuses_it(
    drifting: Runtime,
) -> None:
    runtime = drifting
    told: list[bool] = []
    task = _spawn_entered(runtime, told)
    _lose_from_tree(runtime)
    with pytest.raises(AssertionError, match="tree"):
        runtime.cancel(DUE).join()
    assert task.join(DUE) and told == [True]


def test_a_failure_stops_what_the_tree_misses(drifting: Runtime) -> None:
    runtime = drifting
    told: list[bool] = []
    task = _spawn_entered(runtime, told)
    _lose_from_tree(runtime)
    runtime._fail("rt-io", RuntimeError("died"))  # Private: a runtime thread died
    assert task.join(DUE) and told == [True]
    with pytest.raises(AssertionError, match="tree"):
        runtime.cancel(DUE).join()


def test_shutdown_stops_every_task_the_tree_holds() -> None:
    started = threading.Barrier(4)
    tasks: list[Task] = []

    def wait_for_stop() -> None:
        started.wait(DUE)
        this_task().stop.wait(DUE)

    def owner() -> None:
        scope = Scope(this_task())
        tasks.append(this_task().spawn(wait_for_stop, scope=scope))
        wait_for_stop()

    with Runtime(quiet_lg(), local_config()) as runtime:
        tasks.append(runtime.spawn(owner))
        tasks.append(runtime.spawn(wait_for_stop, scope=Scope(runtime)))
        started.wait(DUE)
        assert len(_walked(runtime)) == 3
    assert all(not task.alive() and not task.lost for task in tasks)
