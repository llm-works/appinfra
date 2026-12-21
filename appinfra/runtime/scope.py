# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks stopped together, by its cancel or its owner's, and waited
for by its join."""

from __future__ import annotations

import asyncio
import functools
import inspect
import threading
from collections.abc import Callable, Coroutine, Iterator
from types import TracebackType
from typing import Any, Generic, Self, cast

from typing_extensions import TypeVar

from .chan import Chan
from .chan.deadline import check_valid, deadline_in, time_left
from .chan.waiter import check_off_io
from .core.base import _Runtime, run_each
from .core.child import _ChildRuntime, _InChildRuntime
from .core.gate import ungated
from .core.loop import was_killed
from .core.node import Branch, Node
from .core.sent import PLAIN, InScope, SentClass
from .core.task import (
    Spawner,
    SpawnsFor,
    Target,
    Task,
    TaskContext,
    TaskDone,
    _running,
    _spawned_as,
    _Task,
)
from .errors import StoppedError
from .gated import Gated
from .timeout import TimeoutPolicy, checked

T = TypeVar("T", bound=Task, default=Task)


class Scope(Branch, Generic[T]):
    """Tasks stopped together: cancel() stops every task still running, and
    join() waits for each to end; leaving its ``with`` block does both, the
    cancel's deadline bounding the wait.

    What one of its tasks spawns through this_task() is in the scope too, and
    a task's failure stays with it. On this_task(), or with an owner, a cancel
    or kill of that task reaches every task of the scope, a level down, also
    once that task has ended; its end alone stops none. See
    docs/api/runtime.md, Scope.

    Example:
        with Scope(this_task()) as scope:
            for conn in listener:
                scope.spawn(serve, conn)
    """

    def __init__(
        self,
        spawner: Spawner,
        *,
        name: str | None = None,
        owner: TaskContext | None = None,
        task_type: type[T] = Task,  # type: ignore[assignment]  # T's default
    ) -> None:
        """A scope on *spawner*: a Runtime, this_task(), a Scheduler, a Pool,
        an After, or a Scope to nest it in. *name* is the default name of its
        tasks.

        Args:
            owner: The task whose cancel reaches the tasks, as this_task(),
                for a *spawner* that gives the scope no parent: not a Scope,
                nor this_task() of another task, also through a Pool or an
                After.
            task_type: The class of its tasks, as spawn() and tasks give them:
                Task, or a subclass that redefines no Task member and whose
                fields are class attributes with defaults, not __slots__. No
                __init__ is called: each field is its default until set.
                For tasks run in another process, or a scope made in a
                task of another process's, defined at module level.

        Raises:
            RuntimeError: For an owner made by hand, not a task's this_task().
            TypeError: For a *task_type* that is not such a class.
            ValueError: For an *owner* where *spawner* gives the parent.
        """
        _check_one_parent(spawner, owner)
        self._task_type = _checked(task_type)
        self._sent: SentClass | None = None  # _in_scope()'s, once made
        # this_task(): what that task spawns through, its runtime or its scope;
        # as this_task() does, no Pool under that scope bounds it. Nor under a
        # scope nested on one made so
        self._on = spawner
        self._in_task: bool = isinstance(spawner, Scope) and spawner._in_task
        if isinstance(spawner, TaskContext) and spawner._spawner is not None:
            self._on = spawner._spawner
            self._in_task = True
        self._name = name
        # Held across a spawn, and taken as a cancel begins: no spawn straddles
        # it, so the cancel sees every task. The spawner must not wait
        self._spawn_lock = threading.Lock()
        # Under the spawn lock: cancel() or kill() came, and the timeout of
        # the first cancel, which a task held later is cancelled with
        self._cancelled = self._killed = False
        self._timeout: float | TimeoutPolicy | None = None
        # An end hook and rt-io take it: never held across a spawn
        self._lock = threading.Lock()
        self._live: dict[int, Task] = {}  # by id, in spawn order, until each ends
        if owner is None and isinstance(spawner, TaskContext):
            owner = spawner
        if owner is not None and owner._task is None:
            raise RuntimeError("the owner is no task's: it was made by hand")
        self._owner = owner
        # In the runtime's tree, kept by the runtime; _live is the lookup by id
        self._node: Node[_Task] = Node(self)

    def _owner_task(self) -> _Task | None:
        """Branch._owner_task()."""
        task = None if self._owner is None else self._owner._task
        return None if task is None else task()

    def _outer(self) -> Scope[Any] | None:
        """Branch._outer(): through any Pool or After in between."""
        on, _ = _past_gates(self._on)
        return on if isinstance(on, Scope) else None

    def _base(self) -> Spawner:
        """What spawns its tasks, under every scope it is nested in."""
        return self._on._base() if isinstance(self._on, Scope) else self._on

    def _default_name(self) -> str | None:
        """The name of a task spawned in it without one, as _hold() gives it:
        that of the first named scope the spawn reaches."""
        for scope, _ in self._reached():
            name = scope.name if isinstance(scope, InScope) else scope._name
            if name is not None:
                return name
        return None

    def _made_class(self) -> type[Task]:
        """The class of the object a spawn through it makes, as _hold() does:
        that of the first typed scope that types the spawn."""
        for scope, types in self._reached():
            if isinstance(scope, InScope):
                return scope.task_type.get() if types else Task
            if types and scope._task_type is not Task:
                return scope._task_type
        return Task

    def _reached(self) -> Iterator[tuple[Scope[Any] | InScope, bool]]:
        """Each scope a spawn through it reaches, this one first, and whether
        it types the spawn: this one does, and one a Pool or an After passes
        it to; one it is nested in does not. In a child, last, the main
        process's Scope there."""
        scope: Scope[Any] = self
        types = True
        while True:
            yield scope, types
            on, types = _past_gates(scope._on)
            if on is None:
                return
            if isinstance(on, _ChildRuntime | _InChildRuntime):
                yield on._main_scope(), types
                return
            if not isinstance(on, Scope):
                return
            scope = on

    def _in_scope(self) -> InScope:
        """The scope as a task of it that runs in another process has it: the
        default name, and _made_class(), whose handles that process makes.
        TypeError if that class does not pickle."""
        made = self._made_class()
        sent = PLAIN if made is Task else self._sent
        if sent is None or sent.made is not made:
            sent = self._sent = SentClass(made)
        return InScope(self._default_name(), sent)

    @property
    def tasks(self) -> tuple[Task, ...]:
        """The tasks still running, in spawn order: its own of its task_type,
        and a nested scope's of that scope's."""
        with self._lock:
            # One marked ended is dropped by its wake just after: not running
            return tuple(task for task in self._live.values() if task.alive())

    def task(self, task_id: int) -> Task | None:
        """The task of *task_id* among tasks, None if it is not; in O(1)."""
        with self._lock:
            task = self._live.get(task_id)
        return task if task is not None and task.alive() else None

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> T:
        """Spawn *fn*(*args*) in the scope, as the spawner's spawn() does; the
        task is of the scope's task_type.

        Raises:
            StoppedError: Once a cancel or kill has reached the scope, or one
                it is nested in, its own or one through the tree; or the owner
                of either has ended with no task left in it.
            TypeError: As the spawner's; and for a task to run in another
                process, or any in a scope made in a task of another process's
                scope, if the task_type is not defined at module level. One
                that process cannot import fails the spawn there that needs it.
        """
        task = self._spawn_for(self, fn, args, name, done, target, derive_lg)
        return cast(T, task)

    def _spawn_for(
        self,
        spawner: Spawner,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """spawn(), for a task whose this_task() spawns through *spawner*: the
        scope, or one nested in it. The rest: as SpawnsFor._spawn_for()."""
        call = (fn, args, name, done, target, derive_lg, task_id)
        if not self._in_task:
            return self._spawn_on(self._base(), spawner, call)
        with ungated():
            return self._spawn_on(self._base(), spawner, call)

    def _spawn_on(self, on: Spawner, spawner: Spawner, call: tuple[Any, ...]) -> Task:
        """Have *on* spawn *call*, _spawn_for()'s, for a task that spawns
        through *spawner*, and hold it."""
        fn, args, name, done, target, derive_lg, task_id = call

        def spawn(name: str | None) -> Task:
            if isinstance(on, SpawnsFor):
                call = (fn, args, name, done, target, derive_lg, task_id)
                return on._spawn_for(spawner, *call)
            # A caller's own: it takes no task id, and binds its own tasks
            return on.spawn(
                fn, *args, name=name, done=done, target=target, derive_lg=derive_lg
            )

        return self._hold(spawn, name)

    def _hold(
        self,
        spawn: Callable[[str | None], Task],
        name: str | None,
        *,
        running: bool = False,
    ) -> Task:
        """Have *spawn* spawn a task, its name *name* or the scope's, and hold
        it as one of the scope's task_type, in every scope this one is nested
        in too. With *running* it runs already: one that comes too late is
        cancelled, not refused."""
        return self._hold_as_is(self._typed(spawn), name, running=running)

    def _typed(
        self, spawn: Callable[[str | None], Task]
    ) -> Callable[[str | None], Task]:
        """*spawn*, its task made one of the scope's task_type."""
        task_type = self._task_type
        if task_type is Task:
            return spawn

        def typed(name: str | None) -> Task:
            return _spawned_as(task_type, lambda: spawn(name))

        return typed

    def _hold_as_is(
        self,
        spawn: Callable[[str | None], Task],
        name: str | None,
        *,
        running: bool,
    ) -> Task:
        """_hold(), the task held as *spawn* gives it, untyped here: a nested
        scope's object is the one its outer scopes hold."""
        with self._spawn_lock:
            if not running:
                self._check_open()
            name = name or self._name
            if isinstance(self._on, Scope):
                task = self._on._hold_as_is(spawn, name, running=running)
            else:
                task = spawn(name)
            with self._lock:
                self._live[task.id] = task
        # Dropped once marked ended, not as it ends: a join in between still
        # waits for it. At once, if it has ended already
        task._once_ended(functools.partial(self._ended, task))
        # A stop meanwhile. Once it is in _live and the tree: a cancel later
        # finds it there. One held running once a kill has come: no kill
        # comes after
        late = self._cancelled_with()
        if self._killed:
            task.kill()
        elif self._cancelled:
            task.cancel(self._timeout)
        elif late is not None:
            task.cancel(late)
        elif not running and self._owner_left():  # let go since the check
            task.cancel()
        return task

    def _check_open(self) -> None:
        """Refuse a spawn once a cancel has reached the scope, or its owner
        has ended and keeps it no more."""
        if self._cancelled or self._node.cancelled is not None:
            raise StoppedError("the scope was cancelled: it takes no more tasks")
        if self._owners_cancel() is not None:
            raise StoppedError(
                "the scope's owner was cancelled: it takes no more tasks"
            )
        if self._owner_left():
            raise StoppedError("the scope's owner has ended: it takes no more tasks")

    def _cancelled_with(self) -> TimeoutPolicy | None:
        """What a cancel that reached the scope gave its tasks: through the
        tree, or through its owner while it holds no task; None if none."""
        if self._node.cancelled is not None:
            return self._node.cancelled
        return self._owners_cancel()

    def _owners_cancel(self) -> TimeoutPolicy | None:
        """What the owner's cancel gives the scope's tasks; None if none came."""
        owner = self._owner_task()
        if owner is None or owner.cancelled is None:
            return None
        return owner.cancelled.next()

    def _owner_left(self) -> bool:
        """True once the owner has ended and holds the scope no more: it held
        no task as the owner ended, or its last has ended since."""
        if self._owner is None:
            return False
        owner = self._owner_task()
        return owner is None or (owner.ended and owner.held_in is None)

    def cancel(self, timeout: float | TimeoutPolicy | None = None) -> Self:
        """Take no more tasks, and cancel every task still running as
        Task.cancel(*timeout*) does: the scope is no level of its own. A task
        held later is cancelled with the first cancel's timeout. Returns at
        once: ``scope.cancel().join()``.

        Raises:
            BaseException: An interrupt a task's end function raised, once
                every task is cancelled.
        """
        checked(timeout)  # before any state: a refused one leaves none
        with self._spawn_lock:  # a spawn under way has added its task by now
            if not self._cancelled:
                self._cancelled, self._timeout = True, timeout
        steps: list[Callable[[], object]] = []
        reached: set[int] = set()
        rt = self._runtime()
        # Through the tree: each task once, at its level, latest first
        if rt is not None:
            marked = rt._cancelled_below_node(self._node, timeout)
            steps = [functools.partial(rt._cancel, t) for t in marked]
            reached = {t.id for t in marked}
        steps += [  # those the tree does not hold
            functools.partial(task.cancel, timeout)
            for task in reversed(self.tasks)
            if task.id not in reached
        ]
        run_each(steps)
        return self

    def kill(self) -> Self:
        """Take no more tasks, and kill every task still running as
        Task.kill() does; returns at once.

        Raises:
            BaseException: An interrupt a task's end function raised, once
                every task is killed.
        """
        with self._spawn_lock:
            self._cancelled = self._killed = True
        steps: list[Callable[[], object]] = []
        reached: set[int] = set()
        rt = self._runtime()
        if rt is not None:  # through the tree, as cancel()
            killed = rt._killed_below_node(self._node)
            steps = [functools.partial(rt._kill, t) for t in killed]
            reached = {t.id for t in killed}
        steps += [task.kill for task in self.tasks if task.id not in reached]
        run_each(steps)
        return self

    def _runtime(self) -> _Runtime | None:
        """The runtime whose tree holds the scope's tasks, once one has
        spawned one; None for a spawner's own, which holds none there."""
        rt = self._node.rt
        return rt if isinstance(rt, _Runtime) else None

    def alive(self) -> bool:
        """True while a task of the scope still runs."""
        return bool(self.tasks)

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for every task to end, those spawned
        meanwhile too; True once all have. As Task.join(), the caller's own
        stop does not cut it short.

        Raises:
            RuntimeError: From one of the scope's own tasks, which cannot wait
                for itself; on an event loop's thread while a task runs, where
                ajoin() is for.
        """
        check_valid(timeout)
        deadline = deadline_in(timeout)
        tasks = self._joinable()
        if tasks and timeout != 0 and asyncio._get_running_loop() is not None:
            raise RuntimeError(
                "join() may block the event loop; await ajoin(), or pass timeout=0"
            )
        if tasks and timeout != 0:
            check_off_io("Scope.join()")
        while tasks:
            if not all(task.join(time_left(deadline)) for task in tasks):
                return False
            # Those a worker had spawned by then, told of meanwhile: ahead of
            # the end of the task that spawned each
            tasks = self.tasks
        return True

    async def ajoin(self, timeout: float | None = None) -> bool:
        """join(), on any event loop, which runs meanwhile.

        Raises:
            RuntimeError: From one of the scope's own tasks: it cannot wait
                for itself.
        """
        check_valid(timeout)
        return await self._joined(self._joinable(), deadline_in(timeout))

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cancel(self._exit_timeout()).join()

    def _exit_timeout(self) -> float | TimeoutPolicy | None:
        """What leaving the block cancels with: the cancel that reached the
        scope already, its own or through its owner; else the default."""
        if self._cancelled:
            return self._timeout
        return self._cancelled_with()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """cancel(), then ajoin() through every cancel of the caller, which is
        raised once the tasks have ended; a runtime task's kill kills them and
        is raised at once."""
        tasks = self.cancel(self._exit_timeout())._joinable()
        if was_killed():  # before the exit began: no wait at all
            self.kill()
            raise asyncio.CancelledError
        await self._through_stops(self._joined(tasks, None))

    def _joinable(self) -> tuple[Task, ...]:
        """The tasks to wait for; RuntimeError if the caller is one of them."""
        tasks = self.tasks
        running = _running()
        own = None if running is None else running.task()
        for task in tasks:
            if task._t is own:
                raise RuntimeError(f"task {task.id} cannot wait for itself")
        return tasks

    async def _joined(self, tasks: tuple[Task, ...], deadline: float | None) -> bool:
        """True once each of *tasks*, and each spawned meanwhile, has ended;
        False at *deadline*."""
        while tasks:
            if not all([await task.ajoin(time_left(deadline)) for task in tasks]):
                return False
            tasks = self.tasks  # as in join()
        return True

    async def _through_stops(self, joins: Coroutine[Any, Any, bool]) -> bool:
        """Await *joins* to its end through every cancel of the caller, then
        raise the last one, as asyncio.TaskGroup waits. A runtime task's kill
        kills the tasks left and is raised at once."""
        running = asyncio.get_running_loop().create_task(joins)
        stop: asyncio.CancelledError | None = None
        while True:
            try:
                ended = await asyncio.shield(running)
                break
            except asyncio.CancelledError as cancel:
                if running.cancelled():  # not the caller's: the loop is ending
                    raise
                if was_killed():
                    self.kill()
                    running.cancel()
                    raise
                stop = cancel  # a stop: the tasks are cancelled already; wait on
        if stop is not None:
            raise stop
        return ended

    def _ended(self, task: Task) -> None:
        """A task's end hook: drop it; neither blocks nor raises."""
        with self._lock:
            self._live.pop(task.id, None)


def _past_gates(on: Spawner) -> tuple[Spawner | None, bool]:
    """What *on* spawns through past any Pool, After or task context, and
    whether a Pool or an After was passed; None past a TaskContext made by
    hand."""
    gated = False
    while isinstance(on, Gated | TaskContext):
        gated = gated or isinstance(on, Gated)
        if on._spawner is None:  # a TaskContext made by hand
            return None, gated
        on = on._spawner
    return on, gated


def _check_one_parent(spawner: Spawner, owner: TaskContext | None) -> None:
    """Refuse an *owner* given where *spawner* gives the scope its parent: a
    Scope it is nested in, or another task's this_task()."""
    if owner is None:
        return
    on = spawner
    while isinstance(on, Gated):
        on = on._spawner
    if isinstance(on, Scope) or (isinstance(on, TaskContext) and on is not owner):
        raise ValueError(
            "a scope on a Scope or on this_task() takes no other owner: "
            "that is its parent already"
        )


def _checked(task_type: type[T]) -> type[T]:
    """*task_type*, if a scope can make its tasks of it: a Task subclass that
    redefines no Task member, __init__ included, which is never called; not
    abstract, and declaring no __slots__, which would leave its fields unset
    or unsettable."""
    if not (isinstance(task_type, type) and issubclass(task_type, Task)):
        raise TypeError(f"task_type must be a Task subclass, got {task_type!r}")
    name = task_type.__name__
    if task_type.__init__ is not Task.__init__:
        raise TypeError(f"task_type {name} has an __init__ of its own")
    if inspect.isabstract(task_type):
        raise TypeError(f"task_type {name} is abstract")
    for cls in task_type.__mro__[: task_type.__mro__.index(Task)]:
        if "__slots__" in cls.__dict__:
            raise TypeError(
                f"task_type {name} has __slots__: its fields are class "
                "attributes with defaults"
            )
    # What its objects end up with, from a mixin on either side of Task too
    redefined = sorted(
        member
        for member in _TASK_MEMBERS
        if inspect.getattr_static(task_type, member)
        is not inspect.getattr_static(Task, member)
    )
    if redefined:
        raise TypeError(f"task_type {name} redefines Task.{redefined[0]}")
    return task_type


class _Plain:
    """What every class statement gets, on the running Python."""


# Per-class annotation data, under the names each Python keeps it
_ANNOTATIONS = {
    "__annotations__",
    "__annotate__",
    "__annotate_func__",
    "__annotations_cache__",
}

# What a task_type may not define: Task's own members, which the scope stops,
# waits for and tracks its tasks with; __new__, which no task of it runs; and
# the attribute hooks, which would run its code wherever the scope or the
# runtime reads or sets a task's fields
_TASK_MEMBERS = (set(vars(Task)) - set(vars(_Plain)) - _ANNOTATIONS - {"__slots__"}) | {
    "__new__",
    "__setattr__",
    "__getattribute__",
    "__delattr__",
}
