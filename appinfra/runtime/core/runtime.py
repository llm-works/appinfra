# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs tasks on its event loop, on threads of their own, or in
child processes."""

from __future__ import annotations

import atexit
import multiprocessing as mp
import pickle
import time
from collections.abc import Callable
from multiprocessing.context import BaseContext
from types import TracebackType
from typing import Any, final

from ...log import Logger
from ..chan.link import Answer, Ask, describe
from ..config import DEFAULT_CONFIG, Config
from ..io import IO
from ..stop import StopToken
from .base import _Runtime
from .child import _ChildRuntime
from .process import _ProcessTask
from .shutdown import IO_STOP_FLOOR
from .task import _Task


@final
class Runtime(_Runtime):
    """Runs tasks: spawn() takes a function, calls it once, from any thread,
    and returns its Task, whose id the runtime assigns and never reuses.

    - an async function: a task on the runtime's event loop (a LoopHost), shared
      by every async task, so one waiting on an await holds no thread
    - any other function: a thread of its own

    A task keeps its outcome: ``task.wait()`` in blocking code, ``await task``
    in a coroutine, as often as wanted. ``task.detach()`` gives up waiting:
    its failure is logged then, as nobody else sees it.

    Every task's token derives from the token of the task that spawned it, or
    from the runtime's. Inside the task, ``this_task()`` says who it is: its
    id, name, token and logger. A task on a thread or the loop runs in a copy
    of the spawner's contextvars, as asyncio's create_task() and to_thread()
    do; a process task's child starts with a fresh context. shutdown()
    stops every task's token, waits for the tasks, and hard-stops those still
    running at its timeout.

    A task its stop ended has no result: wait() raises StoppedError for it,
    and a detached one is not logged as failed. A function that sees the stop
    and returns ends with its result.

    A task spawned with ``done`` is detached, and its TaskDone is sent on that
    channel as it ends, instead: one receiver learns of the ends of many tasks,
    as a Go supervisor reads them from one channel.

    Example:
        with Runtime(lg) as rt:
            server = rt.spawn(serve, port)   # async def serve(port): ...
            rt.spawn(consume, q).detach()    # def consume(q): ...
            server.cancel()
            with contextlib.suppress(StoppedError):
                server.wait(timeout=5.0)
    """

    def __init__(self, lg: Logger, config: Config = DEFAULT_CONFIG) -> None:
        """A runtime not yet started, configured by *config*: how its process
        tasks start and are forced to end, and how long shutdown() waits."""
        super().__init__(lg, config)
        # What a process task's child may ask this runtime, by op
        self._asked: dict[str, Callable[[Any], Any]] = {"task_id": self._ask_task_id}
        # The runtime a process task's child spawns on, pickled to each child
        self._child_runtime = _ChildRuntime(config)

    def start(self) -> None:
        """Start the runtime: its rt-io thread. Its event loop's thread starts
        with the first async task.

        Raises:
            RuntimeError: If the runtime was started already.
        """
        if self._started_runtime:
            raise RuntimeError("runtime was started already")
        io = IO(self._lg)
        io.start()
        self._io = io
        self._started_runtime = True
        # Its threads are daemons, ended unwound at exit: a runtime left running
        # is stopped first, so its tasks see their tokens stop
        atexit.register(self._atexit_stop)

    def _atexit_stop(self) -> None:
        """At interpreter exit: shut down a runtime nothing shut down."""
        try:
            self._shutdown_logging()
        except Exception as e:
            self._lg.warning("runtime shutdown at exit failed", extra={"exception": e})

    @property
    def process_context(self) -> BaseContext:
        """The multiprocessing context a process task's child starts in, by
        the config's start method. A queue, event or value shared with a child
        is made from it, or from process_context()."""
        return mp.get_context(self._config.process.method)

    def _task_for(
        self,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        token: StopToken,
        process: bool,
        derive_lg: str | None,
    ) -> _Task:
        """The task that calls *fn*: in a process if asked, else as any
        runtime's (_Runtime._task_for()). A process task derives its logger
        in its child."""
        if not process:
            return super()._task_for(task_id, name, fn, args, token, False, derive_lg)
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
            token,
            derive_lg,
        )

    def _answer_ask(self, ask: Ask) -> Answer:
        """rt-io: the Answer to a process task's child's *ask*, served from
        _asked: the value, or why there is none."""
        serve = self._asked.get(ask.op)
        if serve is None:
            return Answer(ask.seq, error=f"the runtime serves no ask {ask.op!r}")
        try:
            value = serve(pickle.loads(ask.payload))
            return Answer(ask.seq, payload=pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
        except Exception as e:
            return Answer(ask.seq, error=describe(e))

    def _ask_task_id(self, count: int) -> int:
        """A child's Ask "task_id": reserve *count* ids of this runtime's
        counter for it, and answer the first."""
        if type(count) is not int or count < 1:
            raise ValueError(f"a range of task ids is a positive int, not {count!r}")
        with self._lock:
            first = self._next_task_id
            self._next_task_id += count
            return first

    def _on_close(self) -> None:
        """shutdown() has begun: nothing is left for the exit to shut down."""
        atexit.unregister(self._atexit_stop)

    def _stop_io(self, deadline: float) -> None:
        """Stop rt-io, the runtime's own, in what is left of the budget until
        *deadline*, at least IO_STOP_FLOOR."""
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
        """Shut the runtime down, as shutdown() does. Left by an error, that
        error is the one raised: a task its hard stop did not end is logged
        instead of raised for."""
        if exc is None:
            self.shutdown()
        else:
            self._shutdown_logging()


def process_context() -> BaseContext:
    """The multiprocessing context of the default start method, forkserver,
    for what is shared with a child before any Runtime exists: a queue, event
    or value made from it works in a child of either method a runtime may use,
    spawn too; one from the fork context does not."""
    return mp.get_context(DEFAULT_CONFIG.process.method)
