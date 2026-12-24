# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scope: tasks stopped together, by its cancel or its owner's, and waited
for by its join."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import itertools
import threading
import weakref
from collections.abc import Callable, Container, Coroutine, Iterator, Set
from contextlib import AbstractContextManager
from operator import itemgetter
from types import TracebackType
from typing import Any, Generic, Self, cast

from typing_extensions import TypeVar

from .chan import Chan
from .chan.deadline import check_valid, deadline_in, time_left
from .chan.waiter import check_off_io, on_rt_io
from .core.base import _Runtime
from .core.cancel.node import Branch, Node
from .core.cancel.reach import Reach
from .core.cancel.scope_cancel import ScopeCancel
from .core.cancel.steps import Step, run_each
from .core.cancel.timeout import TimeoutPolicy
from .core.cancel.tree import Tree
from .core.child import _ChildRuntime, _InChildRuntime
from .core.loop import was_killed
from .core.sent import PLAIN, InScope, SentClass
from .core.task import (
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
from .waits import TaskWatcher, _current_watcher

T = TypeVar("T", bound=Task, default=Task)


class Scope(Branch[T], Generic[T]):
    """Tasks stopped together: cancel() stops every task still running, at once
    unless on_cancel() says otherwise, and join() waits for each to end;
    leaving its ``with`` block does both, the cancel's deadline bounding the
    wait.

    It says whose its tasks are, not where they run: spawn() is its owner's,
    and any other spawner's puts a task in it with ``scope=``. What one of its
    tasks spawns through this_task() is in the scope too, and a task's failure
    stays with it. Owned by a task, a cancel or kill of that one reaches every
    task of the scope, a level down, also once it has ended; its end alone
    stops none. See docs/api/runtime.md.

    Example:
        with Scope(this_task()) as scope:
            scope.spawn(watch, listener)
            for conn in listener:
                pool.spawn(serve, conn, scope=scope)
    """

    def __init__(
        self,
        owner: _Runtime | TaskContext | Scope[Any],
        *,
        name: str | None = None,
        task_type: type[T] = Task,  # type: ignore[assignment]  # T's default
    ) -> None:
        """A scope that belongs to *owner*: a Runtime, a task, as its
        this_task(), or another Scope. *name* is the default name of its tasks.

        Args:
            task_type: The class of its tasks, as spawn() and tasks give them:
                Task, or a subclass that redefines no Task member and whose
                fields are class attributes with defaults, not __slots__. No
                __init__ is called: each field is its default until set.
                For tasks run in another process, or a scope made in a
                task of another process's, defined at module level.

        Raises:
            RuntimeError: For an owner made by hand, not a task's this_task().
            TypeError: For an *owner* that is none of these, or a *task_type*
                that is not such a class.
        """
        self._on, self._outer_scope = _place_of(owner)
        self._owner = owner if isinstance(owner, TaskContext) else None
        self._owned = self._owner is not None
        self._task_type = _checked(task_type)
        # _in_scope()'s, once made; for one made in a child, what that one sent
        self._view: InScope | None = None
        self._name = name
        self._name_there = self._name_in_main()
        # What watches the task making it, which may wait for its tasks
        self._watcher = _current_watcher()
        # Held across a spawn, and taken as a cancel begins: no spawn straddles
        # it, so the cancel sees every task. In a child, that spawn waits for
        # rt-io: never taken there
        self._spawn_lock = threading.Lock()
        # Under the spawn lock: cancel() or kill() came, and the first cancel,
        # which a task held later is cancelled with
        self._cancelled = self._killed = False
        self._first_cancel: Reach | None = None
        # An end hook and rt-io take it: never held across a spawn
        self._lock = threading.Lock()
        # By id, until each ends, with its number in spawn order: taken as its
        # spawn begins, as what it spawns elsewhere may be held before it is
        self._live: dict[int, tuple[int, Task]] = {}
        self._numbers = itertools.count()
        # In the runtime's tree, kept by the runtime; _live is the lookup by id
        self._node: Node[_Task] = Node(self)
        if isinstance(self._on, _Runtime):  # a child's stand-in: its first spawn
            self._node.tree = self._on._tree

    def _name_in_main(self) -> str | None:
        """Of one nested in none, in a child: the name of the main process's
        Scope that its owner, not the task making it, is in. None of another."""
        in_child = isinstance(self._on, _ChildRuntime | _InChildRuntime)
        if not in_child or self._outer_scope is not None:
            return None
        there: InScope = self._on._main_scope(self._owner_task())
        return there.name

    def _owner_task(self) -> _Task | None:
        """Branch._owner_task()."""
        task = None if self._owner is None else self._owner._task
        return None if task is None else task()

    def _outer(self) -> Scope[Any] | None:
        """Branch._outer(): its owner if a Scope, else the one its owner is in."""
        return self._outer_scope

    def _default_name(self) -> str | None:
        """The name of a task spawned in it without one, as _hold() gives it:
        that of the first named scope from it outwards; in a child, last, the
        main process's Scope there."""
        scope: Scope[Any] = self
        while scope._name is None and scope._outer_scope is not None:
            scope = scope._outer_scope
        return scope._name_there if scope._name is None else scope._name

    def _in_scope(self) -> InScope:
        """The scope as a task of it that runs in another process has it: the
        default name and the task_type, whose handles that process makes.
        TypeError if that class does not pickle."""
        if self._view is None:
            plain = self._task_type is Task
            sent = PLAIN if plain else SentClass(self._task_type)
            around = [self, *self._around()]
            owners = (scope._owner.id for scope in around if scope._owner is not None)
            self._view = InScope(
                self._default_name(),
                sent,
                owner=next(owners, None),
                orders=any(scope._orders for scope in around),
            )
        return self._view

    def _around(self) -> Iterator[Scope[Any]]:
        """The scopes it is nested in, in this process, innermost first."""
        scope = self._outer_scope
        while scope is not None:
            yield scope
            scope = scope._outer_scope

    @property
    def tasks(self) -> tuple[Task, ...]:
        """The tasks still running, in spawn order: its own of its task_type,
        and a nested scope's of that scope's."""
        with self._lock:
            # One marked ended is dropped by its wake just after: not running
            live = [held for held in self._live.values() if held[1].alive()]
        live.sort(key=itemgetter(0))
        return tuple(task for _, task in live)

    def task(self, task_id: int) -> Task | None:
        """The task of *task_id* among tasks, None if it is not; in O(1)."""
        with self._lock:
            held = self._live.get(task_id)
        return held[1] if held is not None and held[1].alive() else None

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> T:
        """Call *fn*(*args*) as a task in the scope: its owner's spawn(), the
        scope as its scope=. Through no Pool or other spawner: that one's own
        spawn() takes the scope.

        Raises:
            StoppedError: If the scope takes no more tasks; else as
                Runtime.spawn().
        """
        spawned = self._on.spawn(  # its runtime: the same as through the owner
            fn,
            *args,
            name=name,
            done=done,
            target=target,
            derive_lg=derive_lg,
            scope=self,
        )
        return cast(T, spawned)

    def _spawn_on(self, on: SpawnsFor, call: tuple[Any, ...]) -> T:
        """Branch._spawn_on(): StoppedError once a cancel or kill has reached
        the scope or one it is in, or its owner has ended with no task left in
        it; TypeError for a task_type another process that needs it cannot be
        sent."""
        fn, args, name, *rest = call

        def spawn(name: str | None) -> Task:
            return on._spawn_for(self, fn, args, name, *rest)

        return cast(T, self._hold(spawn, name))

    def _hold(
        self,
        spawn: Callable[[str | None], Task],
        name: str | None,
        *,
        spawned: bool = False,
    ) -> Task:
        """Have *spawn* spawn a task, its name *name* or the scope's, and hold
        it as one of the scope's task_type, in every scope this one is nested
        in too. With *spawned* it was spawned elsewhere already: one that comes
        too late is cancelled, not refused."""
        return self._hold_as_is(self._typed(spawn), name, spawned=spawned)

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
        spawned: bool,
        passed_on: bool = False,
    ) -> Task:
        """_hold(), the task held as *spawn* gives it, untyped here: a nested
        scope's object is the one its outer scopes hold. *passed_on*: a scope
        within passes a cancel of this one on, so here only a kill counts."""
        # One spawned elsewhere is held on rt-io, so without the lock: a cancel
        # sets its flags, then looks for tasks; this holds the task, then reads
        # them. So one of the two finds the other
        with contextlib.nullcontext() if spawned else self._spawn_lock:
            if not spawned and (self._killed or not passed_on):
                self._check_open()
            name = name or self._name
            with self._lock:
                number = next(self._numbers)
            if (outer := self._outer_scope) is not None:
                # A task of *outer* owns this scope: its cancel is what counts
                owned = outer._orders and self._owner_task() is not None
                task = outer._hold_as_is(
                    spawn, name, spawned=spawned, passed_on=passed_on or owned
                )
            else:
                task = spawn(name or self._name_there)
            with self._lock:
                self._live[task.id] = number, task
        # Dropped once marked ended, not as it ends: a join in between still
        # waits for it. At once, if it has ended already
        task._once_ended(functools.partial(self._ended, task))
        self._stop_if_late(task, spawned, passed_on)
        return task

    def _stop_if_late(self, task: Task, spawned: bool, passed_on: bool) -> None:
        """Stop *task*, just held, as a stop meanwhile would have. Once it is
        in _live and the tree: a cancel later finds it there. *spawned*, as
        _hold()'s: held so once a kill has come, as no kill comes after;
        *passed_on*, as _hold_as_is()'s."""
        late = self._cancelled_with()
        if self._killed:
            task.kill()
        elif passed_on:
            return
        elif self._first_cancel is not None:
            task._cancel_as(self._first_cancel)
        elif late is not None:
            task._cancel_as(late)
        elif not spawned and self._owner_left():  # let go since the check
            task.cancel()

    def _hold_spawned(self, admit: Callable[[], Task]) -> None:
        """Branch._hold_spawned()."""
        self._hold_as_is(lambda _: admit(), None, spawned=True)

    def _made_by(self, owner: _Task) -> Scope[Any]:
        """Branch._made_by()."""
        own = owner is self._nearest_owned()._owner_task()
        return self if own else MadeElsewhere(self, owner)

    def _watchers(self) -> list[TaskWatcher]:
        """Branch._watchers()."""
        found: list[TaskWatcher] = []
        scope: Scope[Any] | None = self
        while scope is not None:
            if scope._watcher is not None:
                found.append(scope._watcher)
            scope = scope._outer_scope
        return found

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

    def _owner_left(self) -> bool:
        """True once the owner has ended and holds the scope no more: it held
        no task as the owner ended, or its last has ended since."""
        if self._owner is None:
            return False
        owner = self._owner_task()
        return owner is None or (owner.ended and owner.held_in is None)

    def cancel(self, timeout: float | TimeoutPolicy | None = None) -> Self:
        """Take no more tasks, and cancel every task still running as
        Task.cancel(*timeout*) does: the scope is no level of its own. One
        that on_cancel() holds is told later; one that joins later is cancelled
        with the first cancel's timeout. Returns at once:
        ``scope.cancel().join()``.

        Raises:
            BaseException: An interrupt a task's end function raised, once
                every task is cancelled.
        """
        # One for all its tasks. Made first: a refused one leaves no state
        self._cancel_as(self._on._new_cancel(timeout))
        return self

    def on_cancel(self, cancel: ScopeCancel) -> None:
        """Say when each task is told of *cancel*: for a subclass to override,
        without a super() call, as this one holds none. Those *cancel* holds
        are told as its hold() says, all others as this returns.

        Called for each cancel that reaches the scope, its own, that of its
        owner or of what is around it, while a task of it runs, and the task
        that owns it, or the nearest scope around it, if any; for no kill. On
        the cancelling thread: it must be quick, and not wait. One that raises
        holds none."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Note whether *cls* has an on_cancel() of its own."""
        super().__init_subclass__(**kwargs)
        cls._orders = cls.on_cancel is not Scope.on_cancel

    def _passes_on(self) -> bool:
        """Branch._passes_on(): until its owner, or that of the nearest scope
        around it that has one, has ended."""
        if not self._orders:
            return False
        scope = self._nearest_owned()
        owner = scope._owner_task()
        return not scope._owned or (owner is not None and not owner.ended)

    def _pass_on(self, cancel: Reach) -> None:
        """Branch._pass_on()."""
        tree = self._tree()
        if tree is None or not self.tasks:
            self._cancel_all(cancel)
            return
        tree.close(self, cancel)
        others = functools.partial(self._cancel_all, cancel)
        ScopeCancel(self, cancel, tree)._carry_out(self.on_cancel, others)

    def _between_spawns(self) -> AbstractContextManager[Any]:
        """Hold the spawn lock, so that a spawn under way has added its task;
        not on rt-io, as in on_cancel(), which that spawn may wait for: its
        task then finds the stop itself, as in _hold_as_is()."""
        return contextlib.nullcontext() if on_rt_io() else self._spawn_lock

    def _cancel_as(self, cancel: Reach) -> None:
        """cancel(), for one that may be under way already: it reaches the
        tasks as it reached the scope."""
        with self._between_spawns():
            if not self._cancelled:
                self._cancelled, self._first_cancel = True, cancel
        if self._passes_on():
            self._pass_on(cancel)
        else:
            self._cancel_all(cancel)

    def _cancel_all(self, cancel: Reach, but: Container[int] = ()) -> None:
        """Cancel every task as *cancel* reaches it, except those of the ids
        *but* and what they own."""
        tree = self._tree()

        def rest(reached: Set[int]) -> list[Step]:  # those the tree does not hold
            return [
                functools.partial(task._cancel_as, cancel)
                for task in reversed(self.tasks)
                if task.id not in reached
                and (tree is None or not tree.untold(task._t.held_by))
            ]

        # Through the tree: each task once, at its level, latest first
        if tree is not None:
            tree.cancel_scope(self, cancel, rest, but)
        else:
            run_each(rest(frozenset()))

    def kill(self) -> Self:
        """Take no more tasks, and kill every task still running as
        Task.kill() does; returns at once.

        Raises:
            BaseException: An interrupt a task's end function raised, once
                every task is killed.
        """
        with self._between_spawns():
            self._cancelled = self._killed = True

        def rest(reached: Set[int]) -> list[Step]:  # as in cancel()
            return [task.kill for task in self.tasks if task.id not in reached]

        if (tree := self._tree()) is not None:
            tree.kill_scope(self, rest)
        else:
            run_each(rest(frozenset()))
        return self

    def _tree(self) -> Tree | None:
        """The tree that holds the scope's tasks; None for one made in a child
        until it holds its first."""
        tree = self._node.tree
        return tree if isinstance(tree, Tree) else None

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
        self._cancel_as(self._exit_cancel())
        self.join()

    def _exit_cancel(self) -> Reach:
        """What leaving the block cancels with: the cancel that reached the
        scope already, its own or through its owner; else a default one."""
        first = self._first_cancel if self._cancelled else self._cancelled_with()
        return self._on._new_cancel(None) if first is None else first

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
        self._cancel_as(self._exit_cancel())
        tasks = self._joinable()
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


class MadeElsewhere(Scope[Any]):
    """A Scope that a task run in another process made there, as this process
    holds its tasks: in *outer*, and owned by *owner*, that task here."""

    def __init__(
        self,
        outer: _Runtime | Scope[Any],
        owner: _Task | None,
        *,
        name: str | None = None,
        task_type: type[Task] = Task,
    ) -> None:
        """*owner*: None if this process has no such task."""
        super().__init__(outer, name=name, task_type=task_type)
        self._owned_by = None if owner is None else weakref.ref(owner)
        self._owned = owner is not None

    def _owner_task(self) -> _Task | None:
        """Branch._owner_task()."""
        return None if self._owned_by is None else self._owned_by()


def _place_of(owner: object) -> tuple[Any, Scope[Any] | None]:
    """The runtime of a scope that belongs to *owner*, and the Scope it is
    nested in, if any."""
    if isinstance(owner, TaskContext):
        if owner._task is None or owner._binding is None:
            raise RuntimeError("the owner is no task's: it was made by hand")
        owner = owner._binding  # the scope the task is in, or its runtime
    if isinstance(owner, Scope):
        return owner._on, owner
    if isinstance(owner, _Runtime | _ChildRuntime):
        return owner, None
    raise TypeError(
        "a Scope belongs to a Runtime, a task (its this_task()) or another "
        f"Scope, not to {owner!r}"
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
