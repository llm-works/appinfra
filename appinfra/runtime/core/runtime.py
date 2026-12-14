# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs tasks on its event loop, on threads of their own, or in
child processes."""

from __future__ import annotations

import asyncio
import atexit
import functools
import itertools
import multiprocessing as mp

# Imported now, not at the first process start: on import it registers
# multiprocessing's exit hook, which joins every child process. Registered
# before a runtime's own hook, it runs after it, once the runtime has stopped
# its children; registered later, it would wait on children nothing stopped
import multiprocessing.util  # noqa: F401
import pickle
import time
from collections.abc import Callable
from multiprocessing.context import BaseContext
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeGuard, final

from ...log import Logger
from .. import fork
from ..chan import Chan
from ..chan.link import describe
from ..chan.waiter import check_off_io, on_io
from ..config import DEFAULT_CONFIG, Config
from ..errors import NotRunningError
from ..io import IO
from ..scope import Scope
from ..stop import StopSignal
from .args import _task_target
from .base import _Runtime
from .child import _ChildRuntime, sched_refused
from .crossing import Answer, Ask
from .process import _ProcessTask
from .remote import (
    JOIN,
    JOIN_END,
    SPAWN,
    UNJOIN,
    Join,
    RemoteTasks,
    _JoinedTask,
    joined_end,
    serve,
)
from .sent import InScope
from .shutdown import IO_STOP_FLOOR
from .task import Spawner, SpawnsFor, Target, Task, TaskDone, _Task

if TYPE_CHECKING:  # A cycle: a Scheduler is made on a Runtime, which may have one
    from ..scheduler import Scheduler


@final
class Runtime(_Runtime):
    """Runs tasks: spawn() calls a function once and returns its Task. An
    async function runs on the runtime's event loop, any other on a thread
    of its own, either in a process of its own with ``target=Target.ISOLATED``.

    Inside a task, ``this_task()`` gives its id, name, stop and logger.
    shutdown() tells every task to stop, waits, and hard-stops those still
    running.

    Example:
        with Runtime(lg) as rt:
            server = rt.spawn(serve, port)   # async def serve(port): ...
            rt.spawn(consume, q).detach()    # def consume(q): ...
            server.cancel()
            with contextlib.suppress(StoppedError):
                server.wait(timeout=5.0)
    """

    def __init__(
        self,
        lg: Logger,
        config: Config = DEFAULT_CONFIG,
        *,
        spawner: Callable[[Runtime], Scheduler] | None = None,
    ) -> None:
        """A runtime not yet started, configured by *config*.

        *spawner* makes the runtime's spawner: the Scheduler, on the runtime
        it is called with, that places what is spawned SCHED, in every
        process of the runtime; start() calls it.

        Raises:
            ValueError: If the config's default_target is SCHED, and there
                is no spawner.
        """
        if config.default_target is Target.SCHED and spawner is None:
            raise ValueError("default_target SCHED needs the runtime's spawner")
        super().__init__(lg, config)
        self._make_spawner = spawner
        self._spawner: Scheduler | None = None  # set by start()
        # True from start() until the spawner is set, and for good if making it
        # fails: SCHED is refused meanwhile (_placer checks _closing too)
        self._making = False
        # What a process task's child may ask this runtime, by op: each gets
        # the process task whose child asks, and the value it sent
        self._asked: dict[str, Callable[[_ProcessTask, Any], Any]] = {
            SPAWN: self._ask_spawn,
            JOIN: self._ask_join,
            UNJOIN: self._ask_unjoin,
            JOIN_END: self._ask_join_end,
        }
        self._remote: RemoteTasks | None = None  # set by start()
        # Numbers each child process, for the block of its tasks' ids (ids.py)
        self._blocks = itertools.count(1)

    def start(self) -> None:
        """Start the runtime, and make its spawner; it is shut down if that fails.

        Raises:
            RuntimeError: If it was started already, or in a process forked
                while one ran; with a spawner, on an event loop, where
                ``async with`` starts it.
            TypeError: If the spawner function made anything but a Scheduler.
            ValueError: If it made one of another runtime.
        """
        if self._make_spawner is not None:
            _check_may_roll_back()
        self._start()
        try:
            self._set_spawner()
        except BaseException:
            self.shutdown()
            raise

    def _start(self) -> None:
        """start(), without the spawner."""
        fork.check()
        if self._started_runtime:
            raise RuntimeError("runtime was started already")
        io = IO(self._lg)
        io.start()
        self._io = io
        self._remote = RemoteTasks(self._lg, io, self._end_hook, self._lose)
        # Before spawns are taken: one with SCHED is refused until the spawner is set
        self._making = self._make_spawner is not None
        self._started_runtime = True
        fork.began(self)
        # Its threads are daemons, ended unwound at exit: a runtime left running
        # is stopped first, so its tasks see their stops
        atexit.register(self._atexit_stop)

    def _set_spawner(self) -> None:
        """Make the spawner, if there is to be one."""
        if self._make_spawner is None:
            return
        # _making, set by _start(), refuses a SCHED spawn until it is set; on a
        # failure, until shutdown()
        self._spawner = self._checked(self._make_spawner(self))
        self._making = False

    def _checked(self, made: object) -> Scheduler:
        """*made*, what the spawner function returned, if it is a Scheduler of
        this runtime."""
        # A Scheduler alone places a task: a Pool or a Scope only passes it on
        if not _is_scheduler(made):
            raise TypeError(f"spawner must return a Scheduler, not {made!r}")
        if made._rt is not self:
            raise ValueError("spawner returned a Scheduler of another runtime")
        return made

    @property
    def spawner(self) -> Scheduler | None:
        """The Scheduler the spawner function made; None without one."""
        return self._spawner

    def _atexit_stop(self) -> None:
        """At interpreter exit: shut down a runtime nothing shut down."""
        try:
            self.shutdown()
        except Exception as e:
            self._lg.warning("runtime shutdown at exit failed", extra={"exception": e})

    @property
    def process_context(self) -> BaseContext:
        """The multiprocessing context a process task's child starts in; a queue,
        event or value shared with a child is made from it."""
        return mp.get_context(self._config.process.method)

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
        """_Runtime._spawn_for(), or the runtime's spawner's if it is to place
        the task; *target* None is the config's default_target."""
        target = _task_target(target, self._config.default_target)
        placer = self._placer(target)
        call = (spawner, fn, args, name, done, target, derive_lg, task_id)
        if placer is None:
            if target is Target.ISOLATED and isinstance(spawner, Scope):
                spawner._in_scope()  # refused here, not as its child starts
            return super()._spawn_for(*call)
        return placer._spawn_for(*call)

    def _placer(self, target: Target) -> Scheduler | None:
        """The runtime's spawner for a SCHED task, None for any other: a
        SCHED one never runs here. ValueError without a spawner function,
        RuntimeError while the spawner is made, NotRunningError without it."""
        if target is not Target.SCHED:
            return None
        if self._make_spawner is None:
            raise sched_refused()
        spawner = self._spawner
        if spawner is not None:
            return spawner
        if self._making and not self._closing:
            raise RuntimeError(
                "the runtime's spawner is still being made: "
                "spawn with Target.LOCAL or ISOLATED"
            )
        # Not started, or shut down as making it failed
        raise NotRunningError("runtime is not running")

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
        """The task that calls *fn*: in a process if ISOLATED, else as _Runtime's."""
        if target is not Target.ISOLATED:
            call = (task_id, name, fn, args, stop, target, derive_lg)
            return super()._task_for(*call, spawner)
        assert self._io is not None  # started: spawn() checked it
        child = _ChildRuntime(self._config, next(self._blocks), self._sched(spawner))
        return _ProcessTask(
            self._lg,
            self._io,
            self._relay,
            self._answer_ask,
            child,
            self._config.process,
            self._end_hook,
            task_id,
            name,
            fn,
            args,
            stop,
            derive_lg,
        )

    @on_io
    def _answer_ask(self, process: _ProcessTask, ask: Ask) -> Answer:
        """rt-io: the Answer to the *ask* of *process*'s child: the value, or
        why there is none."""
        handler = self._asked.get(ask.op)
        if handler is None:
            return Answer(ask.seq, error=f"the runtime serves no ask {ask.op!r}")
        try:
            value = handler(process, pickle.loads(ask.payload))
            return Answer(ask.seq, payload=pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
        except Exception as e:
            return Answer(ask.seq, error=describe(e))

    def _ask_spawn(self, process: _ProcessTask, data: bytes) -> None:
        """A child's Ask "spawn": spawn the task it requests, as remote.serve()."""
        assert self._io is not None  # a child asks: started
        spawn = functools.partial(self._spawn_asked, process)
        serve(self._lg, self._io, self._delivery, spawn, process, data)

    @on_io
    def _spawn_asked(
        self,
        process: _ProcessTask,
        asker: int | None,
        view: InScope | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """rt-io: spawn what *process*'s child asks for, in the Scope its task
        *asker* is in, or *process*; through the one made there, *view*, if
        not None."""
        on = self._places(process.spawner(), target)
        scope = self._scope_of(asker, process.spawner())
        if view is not None:
            scope = _mirror(on if scope is None else scope, view)
        nested = self._is_nested(process)

        def spawn(name: str | None) -> Task:
            by = on if scope is None else scope
            call = (by, fn, args, name, done, target, derive_lg, task_id)
            if _is_scheduler(on):
                return on._spawn_for(*call, nested=nested)
            return on._spawn_for(*call)

        task = spawn(name) if scope is None else scope._hold(spawn, name)
        if isinstance(task._t, _ProcessTask):
            task._t.nested = nested  # its child's asks come on rt-io: after this
        return task

    def _is_nested(self, process: _ProcessTask) -> bool:
        """True if *process*'s child asks for one of a Scheduler's jobs, for
        another of its own: itself, or through a process task the job spawned."""
        if self._spawner is None:
            return _is_scheduler(process.spawner())
        # With a spawner of the runtime's, that one's jobs alone
        return process.nested or process.spawner() is self._spawner

    def _places(self, starter: Spawner | None, target: Target | None) -> SpawnsFor:
        """What spawns a task with *target* that a child asks for whose process
        task spawns through *starter*: a Scheduler, or this runtime."""
        on = starter if isinstance(starter, SpawnsFor) else self
        # With a spawner of the runtime's, a Scheduler places its own alone
        routed = self._spawner is not None and _is_scheduler(on)
        if on is not self and not routed and not isinstance(on, Scope):
            return on
        placer = self._placer(_task_target(target, self._config.default_target))
        return self if placer is None else placer

    def _sched(self, starter: Spawner) -> bool:
        """True if a SCHED task that a child asks for, whose process task spawns
        through *starter*, has a Scheduler to place it, as _places() finds one:
        the runtime's spawner, or the Scheduler whose worker the child is."""
        return self._make_spawner is not None or _is_scheduler(starter)

    def _scope_of(self, asker: int | None, starter: Spawner | None) -> Scope | None:
        """The Scope of task *asker*; if None, the one *starter* is, if any."""
        if asker is None:
            return starter if isinstance(starter, Scope) else None
        with self._lock:
            t = self._tasks.get(asker)
        scope = None if t is None else t.spawner()
        if not isinstance(scope, Scope):
            raise RuntimeError(f"task {asker} has ended: its scope takes no more of it")
        return scope

    def _ask_join(self, process: _ProcessTask, data: bytes) -> None:
        """A child's Ask "join": hold the task it spawns itself, as Joined, in
        the Scope of the task that spawns it."""
        request: Join = process.decoded(data)
        shared, scope = self._remote, self._scope_of(request.asker, None)
        assert shared is not None and scope is not None  # started; an asker given
        if request.view is not None:
            scope = _mirror(scope, request.view)

        def make(_: Any, task_id: int, stop: StopSignal) -> _Task:
            return _JoinedTask(shared, stop, request)

        def admit(_: str | None) -> Task:
            return self._admit(make, request.key, request.done, scope)

        scope._hold(admit, request.name, running=True)

    def _ask_unjoin(self, process: _ProcessTask, key: int) -> None:
        """A child's Ask "unjoin": the task it asked to hold, task *key*, was
        not spawned after all; nothing if it holds none of that id."""
        assert self._remote is not None  # a child asks: started
        t = self._remote.joined.get(key)
        if t is not None:
            t.unspawned()

    def _ask_join_end(
        self, process: _ProcessTask, asked: tuple[int, bytes, str | None]
    ) -> None:
        """A child's Ask "join_end": how a task it asked to hold ended, one
        with a done there; nothing if it holds none of that id. A lost one is
        held still: its late end follows its loss."""
        assert self._remote is not None  # a child asks: started
        told = joined_end(self._lg, process, *asked)
        t = self._remote.joined.get(asked[0])
        if t is not None:
            t._told(told)

    def _kill(self, t: _Task) -> None:
        """_Runtime._kill(); a task of a child's is killed, and lost, there."""
        if isinstance(t, _JoinedTask):
            t.hard_stop()
        else:
            super()._kill(t)

    def _on_close(self) -> None:
        """shutdown() has begun: unregister the shutdown at exit."""
        atexit.unregister(self._atexit_stop)

    def _stop_io(self, deadline: float) -> None:
        """Stop rt-io by *deadline*, giving it at least IO_STOP_FLOOR seconds."""
        if self._io is not None:
            self._io.stop(max(IO_STOP_FLOOR, deadline - time.monotonic()))

    def __enter__(self) -> Runtime:
        """Start the runtime."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Shut the runtime down."""
        self.shutdown()

    async def __aenter__(self) -> Runtime:
        """Start the runtime; the event loop runs while one that fails is shut down."""
        self._start()
        try:
            self._set_spawner()
        except BaseException:
            await self.ashutdown()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """As __exit__(), in a coroutine: the event loop runs meanwhile."""
        await self.ashutdown()


def _check_may_roll_back() -> None:
    """Refuse a start() whose rollback, shutdown(), would block an event loop
    or a runtime's I/O thread."""
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            "Runtime.start() with a spawner would block the event loop; use async with"
        )
    check_off_io("Runtime.start() with a spawner")


def _mirror(on: Spawner, view: InScope) -> Scope:
    """A Scope made in a child, *view* of it, here: on *on*, the Scope its
    task is in, as the child's is on that task. What a task spawned through
    it is held in. TypeError if its class cannot be imported here."""
    return Scope(on, name=view.name, task_type=view.task_type.get())


def _is_scheduler(spawner: object) -> TypeGuard[Scheduler]:
    """True if *spawner* is a Scheduler."""
    from ..scheduler import Scheduler  # a cycle, as above

    return isinstance(spawner, Scheduler)


def process_context() -> BaseContext:
    """The multiprocessing context of the default start method, forkserver.

    For what is shared with a child before any Runtime exists: a queue, event
    or value made from it works in a child of either start method a runtime
    may use.
    """
    return mp.get_context(DEFAULT_CONFIG.process.method)
