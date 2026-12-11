# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs tasks on its event loop, on threads of their own, or in
child processes."""

from __future__ import annotations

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
from typing import Any, final

from ...log import Logger
from .. import fork
from ..chan import Chan
from ..chan.link import Answer, Ask, describe
from ..config import DEFAULT_CONFIG, Config
from ..io import IO
from ..stop import StopSignal
from .args import _task_target
from .base import _Runtime
from .child import _ChildRuntime
from .process import _ProcessTask
from .remote import JOIN, SPAWN, RemoteTasks, _JoinedTask, serve
from .shutdown import IO_STOP_FLOOR
from .task import Holds, Spawner, SpawnsFor, Target, Task, TaskDone, _Task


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
        make_spawner: Callable[[Runtime], Spawner] | None = None,
    ) -> None:
        """A runtime not yet started, configured by *config*.

        *make_spawner* makes the Scheduler, on the runtime it is called with,
        that places what is spawned with no target or GLOBAL, in every process
        of the runtime; start() calls it."""
        super().__init__(lg, config)
        self._make_spawner = make_spawner
        self._spawner: SpawnsFor | None = None  # set by start()
        # A child asks for what is the spawner's to place. Known before there
        # is one: its workers start as it is made
        self._child_untargeted = Target.LOCAL if make_spawner is None else Target.GLOBAL
        # What a process task's child may ask this runtime, by op: each gets
        # the process task whose child asks, and the value it sent
        self._asked: dict[str, Callable[[_ProcessTask, Any], Any]] = {
            SPAWN: self._ask_spawn,
            JOIN: self._ask_join,
        }
        self._remote: RemoteTasks | None = None  # set by start()
        # Numbers each child process, for the block of its tasks' ids (ids.py)
        self._blocks = itertools.count(1)

    def start(self) -> None:
        """Start the runtime, and make its spawner; it is shut down if that fails.

        Raises:
            RuntimeError: If it was started already, or in a process forked
                while one ran.
            TypeError: If make_spawner made anything but a Scheduler.
            ValueError: If it made one of another runtime.
        """
        fork.check()
        if self._started_runtime:
            raise RuntimeError("runtime was started already")
        io = IO(self._lg)
        io.start()
        self._io = io
        self._remote = RemoteTasks(self._lg, io, self._end_hook, self._lose)
        self._started_runtime = True
        fork.began(self)
        # Its threads are daemons, ended unwound at exit: a runtime left running
        # is stopped first, so its tasks see their stops
        atexit.register(self._atexit_stop)
        if self._make_spawner is not None:
            try:
                self._spawner = self._checked(self._make_spawner(self))
            except BaseException:
                self._shut_down()
                raise

    def _checked(self, made: Spawner) -> SpawnsFor:
        """*made*, what make_spawner returned, if it is a Scheduler of this runtime."""
        # Not a Pool, whose spawn() waits, nor a Scope, whose spawns come back here
        if not (isinstance(made, Task) and isinstance(made, SpawnsFor)):
            raise TypeError(f"make_spawner must return a Scheduler, not {made!r}")
        if made._rt is not self:
            raise ValueError("make_spawner returned a Scheduler of another runtime")
        return made

    @property
    def spawner(self) -> Spawner | None:
        """The Scheduler make_spawner made; None without one."""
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
        nested: bool = False,
    ) -> Task:
        """_Runtime._spawn_for(), or the runtime's spawner's if it is to place
        the task."""
        call = (spawner, fn, args, name, done, target, derive_lg, task_id, nested)
        if self._spawner is None:
            return super()._spawn_for(*call)
        if _task_target(target, Target.GLOBAL) is Target.GLOBAL:
            return self._spawner._spawn_for(*call)
        return super()._spawn_for(*call)

    def _task_for(
        self,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
        target: Target,
        derive_lg: str | None,
    ) -> _Task:
        """The task that calls *fn*: in a process if ISOLATED, else as _Runtime's."""
        if target is not Target.ISOLATED:
            return super()._task_for(task_id, name, fn, args, stop, target, derive_lg)
        assert self._io is not None  # started: spawn() checked it
        return _ProcessTask(
            self._lg,
            self._io,
            self._relay,
            self._answer_ask,
            _ChildRuntime(self._config, next(self._blocks), self._child_untargeted),
            self._config.process,
            self._end_hook,
            task_id,
            name,
            fn,
            args,
            stop,
            derive_lg,
        )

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
        spawn = functools.partial(self._spawn_asked, process.spawner())
        serve(self._lg, self._io, spawn, process, data)

    def _spawn_asked(
        self,
        starter: Spawner | None,
        asker: int | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        *options: Any,
    ) -> Task:
        """Spawn what a child asks for, whose process task spawns through
        *starter*, in the Scope its task *asker* is in, or the process task."""
        on, scope = self._places(starter), self._scope_of(asker, starter)
        # One of a Scheduler's jobs asks for another of its own
        nested = starter is (on if self._spawner is None else self._spawner)

        def spawn(name: str | None) -> Task:
            call = (fn, args, name, *options, nested)
            return on._spawn_for(on if scope is None else scope, *call)

        return spawn(name) if scope is None else scope._hold(spawn, name)

    def _places(self, starter: Spawner | None) -> SpawnsFor:
        """What spawns the tasks asked for by a child whose process task spawns
        through *starter*: the Scheduler it is a worker of, or this runtime."""
        if isinstance(starter, Holds) or not isinstance(starter, SpawnsFor):
            return self
        # With a spawner of the runtime's, a Scheduler places its own alone
        routed = self._spawner is not None and isinstance(starter, Task)
        return self if routed else starter

    def _scope_of(self, asker: int | None, starter: Spawner | None) -> Holds | None:
        """The Scope of task *asker*; if None, the one *starter* is, if any."""
        if asker is None:
            return starter if isinstance(starter, Holds) else None
        with self._lock:
            t = self._tasks.get(asker)
        scope = None if t is None else t.spawner()
        if not isinstance(scope, Holds):
            raise RuntimeError(f"task {asker} has ended: its scope takes no more of it")
        return scope

    def _ask_join(self, process: _ProcessTask, data: bytes) -> None:
        """A child's Ask "join": hold the task it spawns itself, as Joined, in
        the Scope of the task that spawns it."""
        request, kind = process.decoded(data)
        shared, scope = self._remote, self._scope_of(request.asker, None)
        assert shared is not None and scope is not None  # started; an asker given

        def make(_: Any, task_id: int, stop: StopSignal) -> _Task:
            return _JoinedTask(shared, stop, request, kind, None)

        def admit(_: str | None) -> Task:
            return self._admit(make, request.key, None, scope)

        scope._hold(admit, request.name, running=True)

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
        """Start the runtime."""
        self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """As __exit__(), in a coroutine: the event loop runs meanwhile."""
        await self.ashutdown()


def process_context() -> BaseContext:
    """The multiprocessing context of the default start method, forkserver.

    For what is shared with a child before any Runtime exists: a queue, event
    or value made from it works in a child of either start method a runtime
    may use.
    """
    return mp.get_context(DEFAULT_CONFIG.process.method)
