# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime a process task's child spawns on, made on its first spawn."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import threading
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, NamedTuple

from ...log import Logger
from ..chan import Chan, fork
from ..chan.io import IO
from ..chan.proxy import homed_elsewhere
from ..chan.stop import StopSignal
from ..chan.waiter import on_io
from ..config import Config
from ..errors import NotRunningError
from ..waits import TaskWatcher, _current_watcher
from .args import _lg_suffix, _task_name, _task_target
from .base import _Runtime
from .callables import _check_has_result, _makes_coroutine
from .cancel.node import Branch
from .cancel.reach import Reach
from .cancel.timeout import Reduced, TimeoutContext, TimeoutPolicy
from .cancel.tree import stop_policy
from .cross import (
    Added,
    AddedTask,
    Handles,
    Joined,
    Packed,
    RemoteTask,
    at_child_added,
    kind_for,
    packed,
    refuse_added,
    when_told,
)
from .ids import TaskIds
from .sent import InScope
from .task import Binding, H, Target, Task, TaskDone, _spawned_as, _Task

if TYPE_CHECKING:  # A cycle: a Scope is made on a child's runtime too
    from ..scope import Scope


class Asker(NamedTuple):
    """A task the main runtime is told of, as what it spawns here asks: one in
    a Scope of the main process, or a Scheduler's job in none."""

    # The main runtime's, not its own here if a job; None if in no Scope
    task_id: int | None
    scope: InScope  # the Scope it is in, or if in none, its process's


# In such a task: that task. What it spawns here the main runtime holds too
_asker: contextvars.ContextVar[Asker | None] = contextvars.ContextVar(
    "appinfra_runtime_asker", default=None
)


@contextlib.contextmanager
def _asking_as(asker: Asker | None) -> Iterator[None]:
    """A task spawned in the block asks the main runtime as *asker*; if None,
    that one is not told of the LOCAL tasks it spawns, which are in no Scope."""
    token = _asker.set(asker)
    try:
        yield
    finally:
        _asker.reset(token)


def _asker_of(task: _Task | None) -> Asker | None:
    """What *task*, or if None the running one, asks the main runtime as."""
    return _asker.get() if task is None else task._context.get(_asker)


def _view_of(binding: Binding) -> InScope | None:
    """*binding*, a Scope made here, as the main process holds its tasks;
    None for any other. TypeError for a task_type that does not pickle."""
    in_scope = getattr(binding, "_in_scope", None)  # a Scope's
    return None if in_scope is None else in_scope()


def _tell_watchers(task: Task, binding: Binding, spawner: TaskWatcher | None) -> None:
    """Tell *spawner*, and what watches the makers of the Scope *binding* is
    and those around it, that *task* was spawned, and as it ends."""
    watchers = dict.fromkeys([] if spawner is None else [spawner])
    if isinstance(binding, Branch):
        watchers.update(dict.fromkeys(binding._watchers()))
    for watcher in watchers:
        watcher.task_spawned()
        task._when_ended(watcher.task_ended)


_Done = Chan[TaskDone] | None


def _done_senders(done: _Done) -> tuple[_Done, _Done]:
    """spawn()'s *done*, as (sent_here, sent_by_main): the main process sends
    on a Chan of another process, which this process's end would keep the
    TaskDone from."""
    if done is not None and homed_elsewhere(done):
        return None, done
    return done, None


def sched_refused() -> ValueError:
    """The refusal of a SCHED task with no Scheduler to place it."""
    return ValueError("a SCHED task needs the runtime's spawner: it has none")


class _InChildRuntime(_Runtime):
    """A process task's child's runtime: running as made. It starts no
    process: a task not LOCAL is spawned by the main runtime, asked for it."""

    def __init__(
        self,
        lg: Logger,
        config: Config,
        io: IO,
        ids: TaskIds,
        stop: StopSignal,
        scope: InScope,
        sched: bool,
        call: int,
    ) -> None:
        """*scope*: the Scope the process task is in, as InScope gives it;
        *sched* whether a SCHED task has a Scheduler to place it; *call* the
        id of the process task's call, a task here once it is held."""
        super().__init__(lg, config)
        self._scope = scope
        self._sched = sched
        self._call = call
        self._job_asker: Asker | None = None  # job_asker()'s, once called
        # The process task's stop is its runtime's: a task spawned once it is
        # set starts stopped, and those running are cancelled then
        # (cancel_tasks()); no task that runs here outlives it. _told: the
        # cancel of the first Stop with one, for the tasks spawned after it
        # (_cancel_late())
        self._root = stop
        self._told: TimeoutContext | None = None
        self._io = io
        self._ids = ids
        self._started_runtime = True
        self._handles = Handles(lg, io, self._end_hook, self._tree.lose)
        at_child_added(self._hold_added)

    @on_io
    def _hold_added(self, added: Added) -> None:
        """rt-io: hold the task *added* names in the Scope here that the one
        that spawned it is in; cancelled if none takes it, as that one or this
        runtime has ended meanwhile."""

        def make(_: Any, task_id: int, stop: StopSignal) -> _Task:
            return AddedTask(self._handles, stop, added)

        scope = self.binding_of(added.by)
        if not isinstance(scope, Branch):
            refuse_added(added)
            return
        if added.owner is not None:
            with self._lock:
                owner = self._tree.get(added.owner)
            scope = scope if owner is None else scope._made_by(owner)

        def admit() -> Task:
            task_type = added.task_type.get()
            spawn = functools.partial(self._admit, make, added.key, None, scope)
            task = _spawned_as(task_type, spawn)
            _tell_watchers(task, scope, None)
            return task

        try:
            scope._hold_spawned(admit)
        except Exception as e:
            refuse_added(added)
            if not isinstance(e, NotRunningError):
                extra = {"task_id": added.key, "exception": e}
                self._lg.warning("task stopped: its scope cannot hold it", extra=extra)

    def binding_of(self, task_id: int) -> Binding:
        """What the task *task_id* here, a handle too, spawns through: the
        Scope it is in, or this runtime, as also if there is none."""
        with self._lock:
            t = self._tree.get(task_id)
        return self if t is None else t.binding() or self

    def not_told(self, task_id: int, scope: InScope) -> Chan[None] | None:
        """None if binding_of() knows the task *task_id*, in *scope*, or need
        not. Else it is in a Scope made here, and the main runtime may still
        be telling so: a Chan that gets a value once it has, or never will."""
        made_here = self._call in scope.made_in
        if not made_here or self.binding_of(task_id) is not self:
            return None
        told: Chan[None] = Chan(None, process=False)
        when_told(functools.partial(told.post, None))
        return told

    def _spawn_for(
        self,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """_Runtime._spawn_for(); for a task not LOCAL, the handle of the one
        the main runtime spawns. TypeError if its call does not pickle, or its
        Scope's task_type cannot be imported here or, for a Scope made here,
        does not pickle; ValueError for SCHED with no Scheduler to place it."""
        target = _task_target(target, self._config.default_target)
        if target is Target.SCHED and not self._sched:
            raise sched_refused()
        name = _task_name(name)
        # With one, the main runtime holds what is spawned here too, in the
        # asker's Scope if it is in one. Unset on a thread a job started
        asker = _asker.get(self._job_asker)
        if target is Target.LOCAL and asker is None:  # it is not told
            name = name or self._scope.name
            call = (binding, fn, args, name, done, target, derive_lg, task_id)
            return super()._spawn_for(*call)
        # The Scope the main process holds it in: the one made here that it is
        # in, or the main process's own
        view = _view_of(binding)
        held = self._main_scope(None) if view is None else view
        here = (binding, fn, args, name or held.name, done, target, derive_lg)
        # Got before the spawn: a class that cannot be had here spawns nothing
        made = held.task_type.get()
        if asker is not None and target is Target.LOCAL:
            return _spawned_as(made, lambda: self._spawn_joined(asker, view, *here))
        return _spawned_as(made, lambda: self._spawn_asked(asker, view, *here, task_id))

    def job_asker(self) -> Asker:
        """As what a Scheduler's job in no Scope asks the main runtime. From
        the first call on, so does a thread a job started, in no context."""
        if self._job_asker is None:
            self._job_asker = Asker(None, self._scope)
        return self._job_asker

    def _main_scope(self, task: _Task | None) -> InScope:
        """The main process's Scope that *task*, or if None the running one,
        is in, as this process has it; what it spawns here is in it too."""
        asker = _asker_of(task)
        return self._scope if asker is None else asker.scope

    def _spawn_asked(
        self,
        asker: Asker | None,
        view: InScope | None,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target,
        derive_lg: str | None,
        task_id: int | None,
    ) -> Task:
        """The handle of the task the main runtime spawns, asked for it, in
        the Scope *view* is, if not None."""
        _check_has_result(fn)
        # The handle holds done until the request is sent: one never sent
        # sends its end here (RemoteTask._hand_done())
        _, sent_by_main = _done_senders(done)
        # Checked before the call is packed, which hands its Chans over
        options = (name, done, target, _lg_suffix(derive_lg), task_id)
        # Here, not under the runtime's lock: pickling runs the caller's code.
        # Spawned in a Scope of this process, the task is owned
        asker_id = None if asker is None else asker.task_id
        owned = binding is not self
        call = packed(
            fn, args, owned=owned, asker=asker_id, view=view, done=sent_by_main
        )
        return self._spawn_packed(binding, call, *options)

    def _spawn_packed(self, binding: Binding, call: Packed, *options: Any) -> Task:
        """The handle of the task the main runtime spawns to make *call*."""
        fn: Any = call  # stands in for the function until _task_for()
        try:
            task = super()._spawn_for(binding, fn, (), *options)
        except BaseException:
            call.unsent()
            raise
        _tell_watchers(task, binding, _current_watcher())
        # What the caller does next, on any link, comes after the main
        # runtime holds the task: its asker may end there at once
        assert isinstance(task._t, RemoteTask)  # made by _task_for()
        task._t.held()
        return task

    def _spawn_known(
        self, asker: Asker | None, *call: Any, context_id: int | None = None
    ) -> Task:
        """_Runtime._spawn_as(), for a task that runs here and asks the main
        runtime as *asker*."""
        spawn_as = super()._spawn_as

        def spawn() -> Task:
            _asker.set(asker)
            return spawn_as(*call, context_id=context_id)

        # In a copy: the caller's own context, read by _main_scope() from any
        # thread, says throughout which Scope the caller is in
        return contextvars.copy_context().run(spawn)

    def _spawn_joined(
        self,
        asker: Asker,
        view: InScope | None,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target,
        derive_lg: str | None,
    ) -> Task:
        """_Runtime._spawn_for(), for a task the main runtime holds too: in
        the Scope that *asker* is in, if any, as the Scope *view* is, if not
        None."""
        # Before the Scope is told of it: one refused is never held there
        _check_has_result(fn)
        derive_lg = _lg_suffix(derive_lg)
        with self._lock:
            task_id = self._ids.take()
        kind = kind_for(target, _makes_coroutine(fn))
        # Before it runs: what it has the main runtime spawn finds its Scope
        sent_here, sent_by_main = _done_senders(done)
        asked = (asker.task_id, view, sent_by_main)
        joined = Joined(self._lg, task_id, name, kind, *asked)
        options = (name, sent_here, target, derive_lg, task_id)
        try:
            in_none = asker.task_id is None and view is None
            scope = asker.scope if view is None else view
            own = Asker(None if in_none else task_id, scope)
            task = self._spawn_known(own, binding, fn, args, *options)
        except BaseException:
            joined.unspawned()
            raise
        # After the spawn: read only for a detached task, which only the handle
        # returned here can make
        if sent_by_main is not None:
            task._t.done_by = "main"
        joined.follow(task)
        joined.held()  # as _spawn_packed()'s
        return task

    def _task_for(
        self,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
        target: Target,
        derive_lg: str | None,
        binding: Binding,
    ) -> _Task:
        """_Runtime._task_for(); for a call packed by _spawn_for(), its handle."""
        if not isinstance(fn, Packed):
            call = (task_id, name, fn, args, stop, target, derive_lg)
            return super()._task_for(*call, binding)
        return RemoteTask.of(self._handles, task_id, stop, name, fn, target, derive_lg)

    def cancel_tasks(self, ctx: TimeoutContext | None) -> None:
        """The process task was stopped: stop every task of this runtime. With
        *ctx*, the cancel that reached it, each is marked and given its
        deadline first, and one spawned later is too."""
        if ctx is None:
            self._tree.stop_unmarked()
            return
        if self._told is None:  # the first is kept
            self._told = ctx  # before the walk: none missed
        self._tree.stop_beneath(self._call, ctx)

    def _cancel_late(self, t: _Task) -> None:
        """*t* was spawned once the process task was told to stop: cancel it
        as that cancel would have reached it (Tree.stop_beneath())."""
        if (ctx := self._told) is None:  # the link's end: it starts stopped
            return
        self._tree.cancel(t, ctx if t.id == self._call else Reach.beneath(ctx))


class _ChildRuntime:
    """What a process task's child spawns on: a runtime of the child's own,
    made with the root's *config* on the first spawn, its tasks' ids those of
    *block*, and *sched* whether a SCHED task it asks for has a Scheduler to
    place it. Pickled as the three."""

    def __init__(self, config: Config, block: int, sched: bool) -> None:
        self._config = config
        self._block = block
        self._sched = sched
        self._lock = threading.Lock()  # guards everything below
        # Set by open()
        self._parts: tuple[Logger, IO, StopSignal, InScope, int] | None = None
        self._runtime: _InChildRuntime | None = None  # made by the first spawn
        self._stopped = False
        # A Stop's cancel, before the runtime was made
        self._told: TimeoutContext | None = None

    @functools.cached_property
    def _stop_policy(self) -> Reduced:
        """What a cancel() without a timeout is given, as Tree.default."""
        return stop_policy(self._config)

    def _new_cancel(self, timeout: float | TimeoutPolicy | None) -> Reach:
        """_Runtime._new_cancel(), without making the runtime."""
        return Reach.asked(timeout, self._stop_policy)

    def __reduce__(self) -> tuple[type[_ChildRuntime], tuple[Config, int, bool]]:
        """Pickled as what it was made with alone."""
        return (_ChildRuntime, (self._config, self._block, self._sched))

    @property
    def block(self) -> int:
        """The child's number among its runtime's processes: its tasks' ids
        are of that block, and its links name it so."""
        return self._block

    def open(
        self, lg: Logger, io: IO, stop: StopSignal, scope: InScope, call: int
    ) -> None:
        """In the child, before its call: set its logger, rt-io and stop, the
        Scope the process task is in, and the id of its call: the task's."""
        self._parts = (lg, io, stop, scope, call)
        fork.began(self)  # before the first spawn makes a runtime: rt-io runs

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
        scope: Scope[H] | None = None,
    ) -> H:
        """Runtime.spawn() on the child's runtime, made on the first."""
        return self._running().spawn(
            fn,
            *args,
            name=name,
            done=done,
            target=target,
            derive_lg=derive_lg,
            scope=scope,
        )

    def _spawn_for(self, binding: Binding, *call: Any) -> Task:
        """_Runtime._spawn_for() on the child's runtime."""
        return self._running()._spawn_for(binding, *call)

    def _main_scope(self, task: _Task | None) -> InScope:
        """As _InChildRuntime._main_scope(), without making the runtime."""
        assert self._parts is not None  # open() comes before the call
        asker = _asker_of(task)
        return self._parts[3] if asker is None else asker.scope

    def spawn_own(
        self,
        task_id: int,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None,
        derive_lg: str | None,
    ) -> Task:
        """spawn() the child's own call as a task that keeps *task_id*; called
        before the call spawns anything else."""
        runtime = self._running()
        options = (name, None, Target.LOCAL, derive_lg, task_id)
        # The process task itself, which the main process holds: not joined
        return runtime._spawn_known(_asker.get(), runtime, fn, args, *options)

    def cancel_tasks(self, ctx: TimeoutContext | None) -> None:
        """Cancel every task spawned in the child, as beneath *ctx*; the
        process task was stopped."""
        with self._lock:
            runtime = self._runtime
            if runtime is None and ctx is not None and self._told is None:
                self._told = ctx  # for the runtime made later
        if runtime is not None:
            runtime.cancel_tasks(ctx)

    def _running(self) -> _InChildRuntime:
        """The child's runtime, made on the first call; RuntimeError once stopped."""
        with self._lock:
            if self._stopped:
                raise NotRunningError("runtime is not running")
            if self._runtime is None:
                assert self._parts is not None  # open() comes before the call
                lg, io, stop, scope, call = self._parts
                ids = TaskIds(self._block)
                self._runtime = _InChildRuntime(
                    lg, self._config, io, ids, stop, scope, self._sched, call
                )
                self._runtime._told = self._told  # a Stop that came before it
            return self._runtime

    def stop(self, call: _Task) -> None:
        """At the end of *call*, the child's own: cancel its runtime and join
        it, if one was made."""
        with self._lock:
            self._stopped = True
            runtime = self._runtime
        if runtime is not None:
            # Ended for its runtime too, first: its scopes hold no task for it
            runtime._end_hook(call)
            runtime._end()
