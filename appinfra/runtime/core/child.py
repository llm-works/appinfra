# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime a process task's child spawns on, made on its first spawn."""

from __future__ import annotations

import contextlib
import contextvars
import pickle
import threading
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

from ...log import Logger
from .. import fork
from ..chan import Chan
from ..config import Config
from ..errors import NotRunningError
from ..io import IO
from ..stop import StopSignal
from ..waits import _current_watcher
from .args import (
    _check_has_result,
    _lg_suffix,
    _makes_coroutine,
    _task_name,
    _task_target,
)
from .base import _Runtime
from .ids import TaskIds
from .remote import Joined, Packed, RemoteTasks, _RemoteTask, packed
from .task import Spawner, Target, Task, TaskDone, TaskKind, _spawned_as, _Task


class SentClass:
    """A Scope's task_type on its way to another process, restored there on
    first use: a class that process cannot import fails only the spawn that
    needs it. TypeError, as made, for a class that does not pickle."""

    __slots__ = ("_name", "_data", "_made")

    def __init__(self, made: type[Task]) -> None:
        self._name = f"{made.__module__}.{made.__qualname__}"
        try:
            self._data = pickle.dumps(made)  # by reference: module and name
        except (pickle.PicklingError, AttributeError, TypeError) as e:
            raise TypeError(
                f"task_type {made.__qualname__} cannot be sent to another "
                "process: define it at module level"
            ) from e
        self._made: type[Task] | None = made

    def __reduce__(self) -> tuple[Callable[..., SentClass], tuple[str, bytes]]:
        """Pickled as its name and bytes: restored where it is used."""
        return (_sent, (self._name, self._data))

    @property
    def made(self) -> type[Task] | None:
        """The class, if this process has it yet."""
        return self._made

    def get(self) -> type[Task]:
        """The class; TypeError if this process cannot import it."""
        made = self._made
        if made is None:
            try:
                made = self._made = pickle.loads(self._data)
            except Exception as e:
                raise TypeError(
                    f"task_type {self._name} cannot be imported in this process: "
                    "define it in a module it can import, not under "
                    'if __name__ == "__main__":'
                ) from e
        return made


def _sent(name: str, data: bytes) -> SentClass:
    """A SentClass as it arrives: its class not restored yet."""
    sent = object.__new__(SentClass)
    sent._name, sent._data, sent._made = name, data, None
    return sent


PLAIN = SentClass(Task)  # that of a task in no Scope, or one of Task


class InScope(NamedTuple):
    """A Scope of the main process, as another process needs it: a process
    task's child, or a Scheduler's worker. InScope(None, PLAIN) is no Scope."""

    name: str | None  # of a task spawned without one
    task_type: SentClass  # the class the Scope makes its tasks objects of


class Asker(NamedTuple):
    """A task in a Scope of the main process, as what it spawns here asks."""

    task_id: int  # the main runtime's: not its own here if a Scheduler's job
    scope: InScope  # the Scope it is in


# In a task in a Scope of the main process: that task
_asker: contextvars.ContextVar[Asker | None] = contextvars.ContextVar(
    "appinfra_runtime_asker", default=None
)


@contextlib.contextmanager
def _asking_as(asker: Asker | None) -> Iterator[None]:
    """A task spawned in the block asks the main runtime as *asker*, in a
    Scope there; as one in no Scope if None."""
    token = _asker.set(asker)
    try:
        yield
    finally:
        _asker.reset(token)


def _made_for(spawner: Spawner, scope: InScope) -> type[Task]:
    """The class of a task spawned here through *spawner*, in the main
    process's *scope*: through a Scope made here, the one it makes, which a
    Scope nested in another directly does not take from it."""
    made_class = getattr(spawner, "_made_class", None)  # a Scope's
    return scope.task_type.get() if made_class is None else made_class()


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
    ) -> None:
        """*scope*: the Scope the process task is in, as InScope gives it;
        *sched* whether a SCHED task has a Scheduler to place it."""
        super().__init__(lg, config)
        self._scope = scope
        self._sched = sched
        # The process task's stop is its runtime's: a task spawned once it is
        # set starts stopped, and those running are cancelled then
        # (cancel_tasks()); no task that runs here outlives it
        self._root = stop
        self._io = io
        self._ids = ids
        self._started_runtime = True
        self._remote = RemoteTasks(lg, io, self._end_hook, self._lose)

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
        """_Runtime._spawn_for(); for a task not LOCAL, the handle of the one
        the main runtime spawns. TypeError if its call does not pickle, or
        its Scope's task_type cannot be imported here; ValueError for SCHED
        with no Scheduler to place it."""
        target = _task_target(target, self._config.default_target)
        if target is Target.SCHED and not self._sched:
            raise sched_refused()
        name = _task_name(name)
        # In a Scope of the main process: what it spawns is to be too
        asker = _asker.get()
        # The Scope's name and class, as the main process gives them
        scope = self._scope if asker is None else asker.scope
        name = name or scope.name
        # Each class got before the spawn: one that cannot be had here spawns
        # nothing. The handle is made as a Scope of the main process makes it
        if target is Target.LOCAL:
            here = (spawner, fn, args, name, done, target, derive_lg)
            if asker is None:  # in no Scope of the main process
                return super()._spawn_for(*here, task_id)
            made = _made_for(spawner, scope)
            return _spawned_as(made, lambda: self._spawn_joined(asker, *here))
        made = _made_for(spawner, scope)
        _check_has_result(fn)
        # Checked before the call is packed, which hands its Chans over
        options = (name, done, target, _lg_suffix(derive_lg), task_id)
        # Here, not under the runtime's lock: pickling runs the caller's code.
        # Spawned through a Scope of this process, the task is owned
        asker_id = None if asker is None else asker.task_id
        call = packed(fn, args, owned=spawner is not self, asker=asker_id)
        return _spawned_as(made, lambda: self._spawn_packed(spawner, call, *options))

    def _made_class(self) -> type[Task]:
        """The class the main process's Scope makes of what a task here
        spawns: that of the Scope the task is in. TypeError if this process
        cannot import it."""
        asker = _asker.get()
        return (self._scope if asker is None else asker.scope).task_type.get()

    def _spawn_packed(self, spawner: Spawner, call: Packed, *options: Any) -> Task:
        """The handle of the task the main runtime spawns to make *call*."""
        fn: Any = call  # stands in for the function until _task_for()
        try:
            task = super()._spawn_for(spawner, fn, (), *options)
        except BaseException:
            call.unsent()
            raise
        watcher = _current_watcher()
        if watcher is not None:
            watcher.task_spawned()
            task._when_ended(watcher.task_ended)
        return task

    def _spawn_known(self, asker: Asker | None, *call: Any) -> Task:
        """_Runtime._spawn_for(), for a task that runs here and asks the main
        runtime as *asker*."""
        with _asking_as(asker):
            return super()._spawn_for(*call)

    def _spawn_joined(
        self,
        asker: Asker,
        spawner: Spawner,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target,
        derive_lg: str | None,
    ) -> Task:
        """_Runtime._spawn_for(), for a task in the main process's Scope that
        *asker* is in."""
        # Before the Scope is told of it: one refused is never held there
        _check_has_result(fn)
        derive_lg = _lg_suffix(derive_lg)
        with self._lock:
            task_id = self._ids.take()
        kind = TaskKind.LOOP if _makes_coroutine(fn) else TaskKind.THREAD
        # Before it runs: what it has the main runtime spawn finds its Scope
        joined = Joined(self._lg, task_id, name, kind, asker.task_id)
        options = (name, done, target, derive_lg, task_id)
        try:
            own = Asker(task_id, asker.scope)
            task = self._spawn_known(own, spawner, fn, args, *options)
        except BaseException:
            joined.unspawned()
            raise
        assert self._io is not None  # set as made
        joined.follow(self._io, task)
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
        spawner: Spawner,
    ) -> _Task:
        """_Runtime._task_for(); for a call packed by _spawn_for(), its handle."""
        if not isinstance(fn, Packed):
            call = (task_id, name, fn, args, stop, target, derive_lg)
            return super()._task_for(*call, spawner)
        return self._remote.task(task_id, stop, name, fn, target, derive_lg)

    def _kill(self, t: _Task) -> None:
        """_Runtime._kill(); a remote task is killed, and lost, by the main
        runtime. One still pending is discarded here, without waiting for a
        slot: none was sent."""
        if self._end_pending([t]):
            return
        if isinstance(t, _RemoteTask):  # how it runs there is not known here
            t.hard_stop()
        else:
            super()._kill(t)

    def cancel_tasks(self) -> None:
        """The process task was stopped: stop every task of this runtime."""
        with self._lock:
            running = list(self._tasks.values())
        for t in running:
            t.stop_with_runtime()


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
        self._parts: tuple[Logger, IO, StopSignal, InScope] | None = None
        self._runtime: _InChildRuntime | None = None  # made by the first spawn
        self._stopped = False

    def __reduce__(self) -> tuple[type[_ChildRuntime], tuple[Config, int, bool]]:
        """Pickled as what it was made with alone."""
        return (_ChildRuntime, (self._config, self._block, self._sched))

    def open(self, lg: Logger, io: IO, stop: StopSignal, scope: InScope) -> None:
        """In the child, before its call: set its logger, rt-io and stop, and
        the Scope the process task is in."""
        self._parts = (lg, io, stop, scope)
        fork.began(self)  # before the first spawn makes a runtime: rt-io runs

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> Task:
        """Runtime.spawn() on the child's runtime, made on the first."""
        return self._running().spawn(
            fn,
            *args,
            name=name,
            done=done,
            target=target,
            derive_lg=derive_lg,
        )

    def _spawn_for(self, spawner: Spawner, *call: Any) -> Task:
        """_Runtime._spawn_for() on the child's runtime."""
        return self._running()._spawn_for(spawner, *call)

    def _made_class(self) -> type[Task]:
        """_InChildRuntime._made_class() of the child's runtime."""
        return self._running()._made_class()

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

    def cancel_tasks(self) -> None:
        """Cancel every task spawned in the child; the process task was stopped."""
        with self._lock:
            runtime = self._runtime
        if runtime is not None:
            runtime.cancel_tasks()

    def _running(self) -> _InChildRuntime:
        """The child's runtime, made on the first call; RuntimeError once stopped."""
        with self._lock:
            if self._stopped:
                raise NotRunningError("runtime is not running")
            if self._runtime is None:
                assert self._parts is not None  # open() comes before the call
                lg, io, stop, scope = self._parts
                ids = TaskIds(self._block)
                self._runtime = _InChildRuntime(
                    lg, self._config, io, ids, stop, scope, self._sched
                )
            return self._runtime

    def stop(self) -> None:
        """At the end of the child's call: shut its runtime down, if one was made."""
        with self._lock:
            self._stopped = True
            runtime = self._runtime
        if runtime is not None:
            runtime.shutdown()
