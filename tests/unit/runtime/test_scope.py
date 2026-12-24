# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Scope: the task_type it is made with."""

from __future__ import annotations

import contextvars
import itertools
from abc import ABCMeta, abstractmethod
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Config, Runtime, Scheduler, Scope, Task
from appinfra.runtime.chan.waiter import serving_io
from appinfra.runtime.core.base import _Runtime
from appinfra.runtime.core.cancel.tree import Tree
from appinfra.runtime.core.child import Asker, _asker, _ChildRuntime, _InChildRuntime
from appinfra.runtime.core.sent import PLAIN, InScope


def a_runtime() -> MagicMock:
    """What owns a scope here."""
    return MagicMock(spec=Runtime, _tree=MagicMock(spec=Tree))


class Job(Task):
    label: str = ""


class Slotted(Task):
    """A field with no default: unset until its spawner sets it."""

    __slots__ = ("label",)


class EmptySlots(Task):
    """No instance dict at all: its fields can be read, never set."""

    __slots__ = ()
    label: str = ""


class Overrides(Task):
    """Redefines a member the scope stops its tasks with."""

    def cancel(self) -> Task:
        return self


class Allocates(Task):
    """Makes its objects itself."""

    def __new__(cls) -> Allocates:
        return super().__new__(cls)


class Guarded:
    """A mixin whose __setattr__ refuses private names."""

    def __setattr__(self, name: str, value: object) -> None:
        if name.startswith("_"):
            raise AttributeError(name)
        object.__setattr__(self, name, value)


class GuardedFirst(Guarded, Task):
    """The hook from a mixin before Task."""


class GuardedLast(Task, Guarded):
    """The hook from a mixin after Task, which object's would not beat."""


class Sets(Task):
    """Runs its own code on each attribute set."""

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)


class Reads(Task):
    """Runs its own code on each attribute read."""

    def __getattribute__(self, name: str) -> object:
        return object.__getattribute__(self, name)


class Extends(Task):
    """Adds a field and a method of its own."""

    label: str = ""

    def described(self) -> str:
        return f"{self.label} ({self.name})"


class Initialized(Task):
    """Expects an __init__ that a task of it never runs."""

    def __init__(self) -> None:
        self.label = "set"


class Abstract(Task, metaclass=ABCMeta):
    @abstractmethod
    def describe(self) -> str: ...


@pytest.mark.parametrize(
    "task_type, message",
    [
        (object, "must be a Task subclass"),
        (Task._of(MagicMock(), MagicMock()), "must be a Task subclass"),
        (Scheduler, "has an __init__ of its own"),
        (Initialized, "has an __init__ of its own"),
        (Abstract, "is abstract"),
        (Slotted, "has __slots__"),
        (EmptySlots, "has __slots__"),
        (Overrides, "redefines Task.cancel"),
        (Allocates, "redefines Task.__new__"),
        (Sets, "redefines Task.__setattr__"),
        (Reads, "redefines Task.__getattribute__"),
        (GuardedFirst, "redefines Task.__setattr__"),
        (GuardedLast, "redefines Task.__setattr__"),
    ],
    ids=[
        "not a Task",
        "a Task, not a class",
        "Scheduler",
        "own __init__",
        "abstract",
        "slots",
        "empty slots",
        "a Task member",
        "__new__",
        "__setattr__",
        "__getattribute__",
        "a hook from a mixin before Task",
        "a hook from a mixin after Task",
    ],
)
def test_a_task_type_its_tasks_cannot_be_made_of_is_refused(
    task_type: object, message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        Scope(a_runtime(), task_type=task_type)  # type: ignore[arg-type]


@pytest.mark.parametrize("task_type", [Task, Job, Extends])
def test_task_and_a_subclass_are_taken(task_type: type[Task]) -> None:
    Scope(a_runtime(), task_type=task_type)


class TestInAnotherProcess:
    """What a process that runs a scope's task gets of the scope."""

    def test_its_own_task_type(self) -> None:
        assert Scope(a_runtime(), task_type=Job)._in_scope().task_type.get() is Job

    def test_a_nested_scopes_task_type_is_its_own_too(self) -> None:
        outer = Scope(a_runtime(), task_type=Job)
        assert Scope(outer)._in_scope().task_type.get() is Task
        assert Scope(outer, task_type=Extends)._in_scope().task_type.get() is Extends

    def test_an_unnamed_scope_names_as_the_one_it_is_nested_in(self) -> None:
        outer = Scope(a_runtime(), name="outer")
        assert Scope(Scope(outer))._in_scope().name == "outer"
        assert Scope(outer, name="own")._in_scope().name == "own"

    def test_a_task_type_not_at_module_level_is_refused(self) -> None:
        class Local(Task):
            pass

        with pytest.raises(TypeError, match="define it at module level"):
            Scope(a_runtime(), task_type=Local)._in_scope()


def test_the_outer_scope_of_one_on_a_child_runtime_asks_that_runtime_nothing() -> None:
    child = MagicMock(spec=_ChildRuntime)
    scope = Scope(child)
    child._main_scope.side_effect = AssertionError("the main scope was asked for")
    assert scope._outer() is None
    assert Scope(scope)._outer() is scope


def test_a_scope_made_in_a_child_has_its_name_without_making_a_runtime() -> None:
    child = _ChildRuntime(Config(), 1, False)
    child._parts = (MagicMock(), MagicMock(), MagicMock(), InScope("outer", PLAIN), 1)
    assert Scope(Scope(child))._default_name() == "outer"
    assert child._runtime is None


def test_a_scope_made_in_a_child_names_its_tasks_itself() -> None:
    """Whatever spawns them: no spawner there has to know the name."""
    child = MagicMock(spec=_ChildRuntime)
    child._main_scope.return_value = InScope("outer", PLAIN)
    spawn = MagicMock()
    Scope(Scope(child))._hold(spawn, None)
    Scope(Scope(child))._hold(spawn, "own")
    assert [call.args for call in spawn.call_args_list] == [("outer",), ("own",)]


def test_one_that_runs_is_held_while_a_spawn_in_the_scope_waits() -> None:
    """A child's spawn waits for rt-io, which holds what runs elsewhere: it
    must not wait for that spawn in turn."""
    child = MagicMock(spec=_ChildRuntime)
    child._main_scope.return_value = InScope(None, PLAIN)
    scope, running = Scope(child), MagicMock()

    def spawn(_: str | None) -> MagicMock:
        assert scope._spawn_lock.locked()
        scope._hold_spawned(lambda: running)
        return MagicMock()

    scope._hold(spawn, None)
    assert running in scope.tasks


def test_tasks_are_in_spawn_order_whichever_is_held_first() -> None:
    """What a task spawns elsewhere may be held before that task's own spawn
    has returned, in the scopes around too."""
    child = MagicMock(spec=_ChildRuntime)
    child._main_scope.return_value = InScope(None, PLAIN)
    outer = Scope(child)
    scope, member, sibling = Scope(outer), MagicMock(), MagicMock()

    def spawn(_: str | None) -> MagicMock:
        scope._hold_spawned(lambda: sibling)
        return member

    scope._hold(spawn, None)
    assert scope.tasks == outer.tasks == (member, sibling)


@pytest.mark.parametrize("stop", ["cancel", "kill"])
def test_one_that_runs_held_as_a_stop_begins_is_stopped(stop: str) -> None:
    """The stop comes before the scope lists the task, so finds none: the
    hold does it."""
    child = MagicMock(spec=_ChildRuntime)
    child._main_scope.return_value = InScope(None, PLAIN)
    scope, running = Scope(child), MagicMock()

    def admit() -> MagicMock:
        getattr(scope, stop)()
        return running

    scope._hold_spawned(admit)
    assert running._cancel_as.called is (stop == "cancel")
    assert running.kill.called is (stop == "kill")


class OnceLock:
    """Fails where a lock held already would wait."""

    held = False

    def __enter__(self) -> None:
        assert not self.held, "waits for the spawn under way"
        self.held = True

    def __exit__(self, *_: object) -> None:
        self.held = False


@pytest.mark.parametrize("stop", ["cancel", "kill"])
def test_a_stop_on_rt_io_does_not_wait_for_a_spawn_in_the_scope(stop: str) -> None:
    """As that of an on_cancel() for another scope: in a child the spawn waits
    for rt-io in turn. Its task finds the stop once held."""
    child = MagicMock(spec=_ChildRuntime)
    child._main_scope.return_value = InScope(None, PLAIN)
    scope, task = Scope(child), MagicMock()
    scope._spawn_lock = OnceLock()

    def spawn(_: str | None) -> MagicMock:
        with serving_io():
            getattr(scope, stop)()
        return task

    scope._hold(spawn, None)
    assert task._cancel_as.called is (stop == "cancel")
    assert task.kill.called is (stop == "kill")


@pytest.mark.parametrize("at", [1, 2])
@pytest.mark.parametrize("hold_first", [True, False])
@pytest.mark.parametrize("stop", ["cancel", "kill"])
def test_a_stop_and_a_hold_find_each_other_wherever_they_meet(
    stop: str, hold_first: bool, at: int
) -> None:
    """One runs whole as the other is about to take a lock, its *at*-th: the
    hold must list the task before it looks for a stop, and the stop must be
    set before it looks for tasks."""
    child = MagicMock(spec=_ChildRuntime)
    child._main_scope.return_value = InScope(None, PLAIN)
    scope, running = Scope(child), MagicMock()
    calls = [lambda: scope._hold_spawned(lambda: running), getattr(scope, stop)]
    first, second = calls if hold_first else reversed(calls)
    second = MagicMock(side_effect=second)
    taken = itertools.count(1)

    class Meeting:
        def __init__(self, lock: Any) -> None:
            self.lock = lock

        def __enter__(self) -> None:
            if next(taken) == at:
                second()
            self.lock.acquire()

        def __exit__(self, *_: object) -> None:
            self.lock.release()

    scope._lock = Meeting(scope._lock)
    scope._spawn_lock = Meeting(scope._spawn_lock)
    first()
    second.assert_called_once()
    assert running._cancel_as.called is (stop == "cancel")
    assert running.kill.called is (stop == "kill")


def test_a_spawn_in_a_child_leaves_the_spawning_tasks_context_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another task may read there, meanwhile, which scope that task is in."""
    asker = Asker(1, InScope("its own", PLAIN))
    caller = contextvars.copy_context()
    seen: list[Asker | None] = []

    def spawn_as(*_: Any, **__: Any) -> None:
        seen.extend((_asker.get(), caller.get(_asker)))

    monkeypatch.setattr(_Runtime, "_spawn_as", spawn_as)
    runtime = object.__new__(_InChildRuntime)
    caller.run(runtime._spawn_known, asker)
    assert seen == [asker, None]
