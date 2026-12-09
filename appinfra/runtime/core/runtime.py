# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs tasks on its event loop, on threads of their own, or in
child processes."""

from __future__ import annotations

import atexit
import functools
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
from ..chan.link import Answer, Ask, describe
from ..config import DEFAULT_CONFIG, Config
from ..io import IO
from ..stop import StopSignal
from .base import _Runtime
from .child import _ChildRuntime
from .process import _ProcessTask
from .remote import SPAWN, serve
from .shutdown import IO_STOP_FLOOR
from .task import SpawnsFor, Target, _Task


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

    def __init__(self, lg: Logger, config: Config = DEFAULT_CONFIG) -> None:
        """A runtime not yet started, configured by *config*."""
        super().__init__(lg, config)
        # What a process task's child may ask this runtime, by op: each gets
        # the process task whose child asks, and the value it sent
        self._asked: dict[str, Callable[[_ProcessTask, Any], Any]] = {
            "task_id": self._ask_task_id,
            SPAWN: self._ask_spawn,
        }
        # The runtime a process task's child spawns on, pickled to each child
        self._child_runtime = _ChildRuntime(config)

    def start(self) -> None:
        """Start the runtime; RuntimeError if it was started already, and in a
        process forked while one ran."""
        fork.check()
        if self._started_runtime:
            raise RuntimeError("runtime was started already")
        io = IO(self._lg)
        io.start()
        self._io = io
        self._started_runtime = True
        fork.began(self)
        # Its threads are daemons, ended unwound at exit: a runtime left running
        # is stopped first, so its tasks see their stops
        atexit.register(self._atexit_stop)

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
            self._child_runtime,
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
        """A child's Ask "spawn": spawn the task it requests, as remote.serve(),
        through what *process* spawns through: this runtime, a Scope, or the
        Scheduler it is a worker of."""
        assert self._io is not None  # a child asks: started
        spawner = process.spawner()
        through: SpawnsFor = spawner if isinstance(spawner, SpawnsFor) else self
        spawn = functools.partial(through._spawn_for, through)
        serve(self._lg, self._io, spawn, process, data)

    def _ask_task_id(self, process: _ProcessTask, count: int) -> int:
        """A child's Ask "task_id": reserve *count* ids and answer the first."""
        if type(count) is not int or count < 1:
            raise ValueError(f"a range of task ids is a positive int, not {count!r}")
        with self._lock:
            first = self._next_task_id
            self._next_task_id += count
            return first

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
