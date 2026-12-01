# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime: runs tasks on its event loop or on threads of their own."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import functools
import inspect
import multiprocessing as mp
import operator
import pickle
import threading
import time
from collections.abc import Callable
from multiprocessing.context import BaseContext
from types import TracebackType
from typing import Any, final

from ..log import Logger, LoggerFactory
from .chan import Chan, ClosedError
from .chan.chan import _copied
from .chan.link import Answer, Ask, describe
from .chan.proxy import _ChanProxy
from .config import DEFAULT_CONFIG, Config
from .current import _current_token
from .errors import StoppedError
from .ids import TaskIds
from .io import IO
from .loop import LoopHost, _LoopTask
from .process import _ProcessTask
from .relay import relay
from .stop import StopToken
from .task import Task, TaskDone, _in_task, _Task
from .thread import _ThreadTask

# Seconds stop() waits for rt-io at least, once its budget is spent: an idle
# rt-io ends well within it, so it is joined; a busy one (a payload slow to
# encode or decode) adds at most this past the budget
IO_STOP_FLOOR = 0.1


@final
class Runtime:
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
    do; a process task's child starts with a fresh context. stop() stops
    every task's token, cancels the tasks on the loop, and waits for the ones
    on threads.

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
        tasks start and are forced to end, and how long stop() waits."""
        self._lg = lg
        self._config = config
        self._host = LoopHost()
        # The process's rt-io for this runtime's links: made and started by
        # start(), stopped last by stop()
        self._io: IO | None = None
        # Where the records the children log are handled; its thread, if it
        # has one, starts with the first record. Closed after rt-io
        self._relay = relay(lg, config.process.logs)
        self._root = StopToken()
        self._lock = threading.Lock()  # guards everything below
        # The tasks still running, for stop(); a task keeps its own outcome
        self._tasks: dict[int, _Task] = {}
        self._next_task_id = 1
        self._started_runtime = False
        self._closing = False
        # TaskDones awaiting room on a full done channel; loop thread only.
        # Held here: the loop keeps only a weak reference to a task
        self._sending: set[asyncio.Task[None]] = set()
        # One bound method every task reports its end to, not one per task
        self._end_hook = self._on_end
        # What a process task's child may ask this runtime, by op
        self._asked: dict[str, Callable[[Any], Any]] = {"task_id": self._ask_task_id}
        # The runtime a process task's child spawns on, pickled to each child
        self._child_runtime = _ChildRuntime(config)
        # Set in a process task's child (_in_child()): its tasks' ids come
        # from the root's ranges, its rt-io is the child's, and it starts no
        # process
        self._ids: TaskIds | None = None

    @classmethod
    def _in_child(cls, lg: Logger, config: Config, io: IO, ids: TaskIds) -> Runtime:
        """A process task's child's runtime, running: on the child's *io*,
        which the child stops, its tasks' ids from *ids*. Its stop is the
        child's, at the end of the call: nothing at exit."""
        rt = cls(lg, config)
        rt._io, rt._ids = io, ids
        rt._started_runtime = True
        return rt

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
        """At interpreter exit: stop a runtime nothing stopped."""
        try:
            self.stop()
        except Exception as e:
            self._lg.warning("runtime stop at exit failed", extra={"exception": e})

    @property
    def config(self) -> Config:
        """What the runtime is configured with."""
        return self._config

    @property
    def process_context(self) -> BaseContext:
        """The multiprocessing context a process task's child starts in, by
        the config's start method. A queue, event or value shared with a child
        is made from it, or from process_context()."""
        return mp.get_context(self._config.process.method)

    # -- spawn --------------------------------------------------------------

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        token: StopToken | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Call *fn*(*args*) as a task: on the loop if it is an async function,
        else on a thread of its own, or in a process of its own if *process*.
        Returns the task. Inside it, this_task() says who it is: its id, name,
        token and logger.

        Args:
            fn: The function to call.
            *args: Its arguments.
            name: Who the task is: on its handle, its thread or asyncio task,
                its process, its log records and its TaskDone.
            token: The token the task's derives from, instead of the spawning
                task's or the runtime's. stop() stops the task all the same.
            done: A channel the task's TaskDone is sent on as it ends; one
                channel can take the ends of many tasks. The task is detached:
                not waited for, its failure sent, not logged. The ending task
                does not wait for room: an end that finds the channel full
                waits on the loop, so ends come in end order only while there
                is room, and one still waiting when the runtime stops is lost.
                On a closed channel the end is dropped. A process channel, or
                a process's proxy of one, gets the end as it was when the task
                ended; one that cannot be pickled and unpickled again is sent
                with a RuntimeError naming why, in place of its result and
                error.
            process: Call *fn* in a child process, started with the runtime's
                configured start method (``forkserver`` unless its Config says
                ``spawn``): *fn* and *args* are pickled, so *fn* is defined at
                module level, and process creation goes under ``if __name__ ==
                "__main__":``. Its result or exception comes back pickled; an
                exception carries the child's traceback as a note, which a
                done process channel keeps. The child starts with a fresh
                context: it does not see the spawner's contextvars;
                this_task() works there, as the child sets it up itself. The
                child's token stops with the task's, or once the parent is
                gone. A child that exits without an outcome fails the task
                with ProcessExitError. stop() kills one still running past its
                timeout.
            derive_lg: A logger of the task's own, derived from the runtime's
                with this suffix (``<runtime lg>/<suffix>``), as
                this_task().lg; without one the task logs through the
                runtime's logger, shared by every task. The factory keeps
                each derived logger: a suffix tasks share is one logger
                however many use it, a suffix of each task's own adds one
                per task. The caller picks the suffix, and owns a clash with
                another logger's name. A process task derives it in its
                child, from the runtime's logger as carried there.

        Raises:
            TypeError: If *name* or *derive_lg* is not a string, or *process*
                is asked for an async function: a child has no event loop.
            ValueError: If *derive_lg* is empty.
            RuntimeError: If the runtime is not running.
        """
        name = _task_name(name)
        derive_lg = _lg_suffix(derive_lg)
        reserved = self._reserved_id(fn, process)
        if token is None:
            parent = _current_token()
            token = self._root if parent is None else parent
        token = token.child()
        with self._lock:
            if not self._started_runtime or self._closing:
                token.detach()
                raise RuntimeError("runtime is not running")
            task_id = self._take_task_id() if reserved is None else reserved
            try:
                t = self._task_for(task_id, name, fn, args, token, process, derive_lg)
            except BaseException:  # e.g. derive_lg's name held by a library's logger
                token.detach()
                raise
            t.bind(self)
            t.done_chan = done
            t.detached = done is not None
            self._tasks[task_id] = t
            # Under the lock, so stop() never finds a task here not launched
            self._launch(t)
        return Task._of(self, t)

    def _reserved_id(self, fn: Callable[..., Any], process: bool) -> int | None:
        """Refuse a process task this runtime cannot start; in a child, the
        new task's id, taken before spawn() holds the lock, as taking a range
        waits for the root. None at the root: the lock's counter gives it.

        Raises:
            TypeError: If *process* is asked for an async function.
            RuntimeError: If *process* is asked in a child.
        """
        if process and _async_callable(fn):
            raise TypeError("an async function runs on the loop, not in a process")
        if process and self._ids is not None:
            raise RuntimeError(
                "only the root runtime starts processes: a process task's child "
                "runs thread and async tasks"
            )
        return None if self._ids is None else self._ids.take()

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
        """The task that calls *fn*: in a process if asked, on the loop if it
        is an async function, else on a thread. It logs through the runtime's
        logger, or one derived with *derive_lg*: here, or in a process task's
        child."""
        if process:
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
        lg = (
            self._lg if derive_lg is None else LoggerFactory.derive(self._lg, derive_lg)
        )
        if inspect.iscoroutinefunction(fn):
            return _LoopTask(
                lg, self._end_hook, self._host, task_id, name, fn, args, token
            )
        return _ThreadTask(lg, self._end_hook, task_id, name, fn, args, token)

    def _take_task_id(self) -> int:
        """The next task id, under the lock: one counter for the tasks here
        and in every process task's child, never reused (ints do not wrap)."""
        task_id = self._next_task_id
        self._next_task_id += 1
        return task_id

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

    def _launch(self, t: _Task) -> None:
        """Launch *t*; under the lock. A task the loop refuses leaves the
        runtime and its token the tree."""
        try:
            t.launch()
        except BaseException:
            del self._tasks[t.id]
            t.token.stop()
            t.token.detach()
            raise

    # -- a task's waits: Task.wait(), await task, Task.detach() --------------

    def _wait(self, t: _Task, timeout: float | None) -> Any:
        """Task.wait(): block until *t* has ended, then its outcome. Refused in
        *t*'s own context: its own thread, or a worker it handed its context
        to (asyncio.to_thread()), which *t* waits for in turn."""
        if _in_task(t):
            raise RuntimeError(f"task {t.id} cannot wait for itself")
        with self._lock:
            if t.detached:
                raise RuntimeError(f"task {t.id} is detached")
            # Its outcome is settled once the end is recorded, though its
            # thread may not have run its last line yet: no wait for it then
            ended = t.ended
        # For both kinds: joining a thread blocks the loop as much as an
        # Event.wait() on it does. An ended task can still be collected
        if not ended and self._host.on_loop_thread():
            raise RuntimeError(f"waiting for task {t.id} on the loop would block it")
        if not ended and not t.join(timeout):
            raise TimeoutError(f"task {t.id} is still running")
        return _outcome(t)

    async def _await(self, t: _Task) -> Any:
        """``await task``: as _wait(), on the caller's loop, which a wake from
        _on_end() resumes. Cancelled, it leaves no wake behind."""
        if _in_task(t):
            raise RuntimeError(f"task {t.id} cannot wait for itself")
        loop = asyncio.get_running_loop()
        ended: asyncio.Future[None] = loop.create_future()

        def wake() -> None:
            with contextlib.suppress(RuntimeError):  # the loop has closed
                loop.call_soon_threadsafe(_resolve, ended)

        with self._lock:
            if t.detached:
                raise RuntimeError(f"task {t.id} is detached")
            if t.ended:
                ended.set_result(None)
            else:
                if t.wakes is None:
                    t.wakes = []
                t.wakes.append(wake)
        try:
            await ended
        finally:
            with self._lock:
                if t.wakes is not None and wake in t.wakes:
                    t.wakes.remove(wake)
        return _outcome(t)

    def _detach(self, t: _Task) -> None:
        """Task.detach(): nobody waits for *t*; its failure is logged, now if
        it has ended, else by _on_end()."""
        with self._lock:
            if t.detached:
                return
            t.detached = True
            ended = t.ended
        if ended:
            self._log_failure(t)

    def _stop(self, t: _Task, timeout: float) -> None:
        """Task.stop(): cancel *t*; a killable one still running *timeout*
        seconds on is terminated, then killed the config's grace later, on
        rt-io's timers, which a held loop does not delay. Once rt-io has
        stopped, they are dropped: stop() escalates instead."""
        t.cancel()
        if not t.killable or t.ended:
            return
        io = self._io
        assert io is not None  # a killable task is spawned on a started runtime
        grace = self._config.process.grace
        io.call_at(
            time.monotonic() + timeout,
            functools.partial(_terminate_late, io, t, grace),
        )

    def _on_end(self, t: _Task) -> None:
        """Once *t*'s call has ended: forget it, wake the awaits waiting for
        it, then, if it is detached, send its end on its *done*, or log its
        failure if it has none."""
        with self._lock:
            t.ended = True
            self._tasks.pop(t.id, None)
            wakes, t.wakes = t.wakes, None
            detached = t.detached
        for wake in wakes or ():
            wake()
        if not detached:
            return
        if t.done_chan is None:
            self._log_failure(t)
            return
        self._send_done(t.done_chan, TaskDone(t.id, t.name, t.result, _error(t)))

    def _send_done(self, chan: Chan[TaskDone], end: TaskDone) -> None:
        """Send *end* without waiting, on the ending task's thread or the
        loop's: neither may block on a receiver. A full channel gets it from
        the loop, once it has room. A process channel gets a snapshot of it,
        taken now: sent later, the result would go as another thread had
        changed it since. A proxy sends only from the loop: its send is a call
        to the channel's home, which the ending thread would wait on, and the
        loop must not."""
        if chan._process:  # Private: a process channel, or a proxy of one
            end = _snapshot(end)
        if isinstance(chan, _ChanProxy):
            self._send_on_loop(chan, end)
            return
        try:
            chan.send(end, timeout=0)
        except TimeoutError:
            self._send_on_loop(chan, end)
        except ClosedError:
            pass  # nobody receives any more

    def _send_on_loop(self, chan: Chan[TaskDone], end: TaskDone) -> None:
        """Send *end* from the loop, once *chan* has room."""
        # Through the host's gate: once it is stopping, the send would start
        # after the loop took the tasks to cancel, and outlive the loop; the
        # end is dropped instead. An empty context: the ending task's has its
        # stopped token, which would end the wait at once
        with contextlib.suppress(RuntimeError):  # the loop is stopping
            self._host._schedule(
                functools.partial(
                    contextvars.Context().run, self._send_later, chan, end
                )
            )

    def _send_later(self, chan: Chan[Any], value: Any) -> None:
        """On the loop: await room for *value* in an asyncio task of its own."""
        sending = asyncio.get_running_loop().create_task(_asend(chan, value))
        self._sending.add(sending)
        sending.add_done_callback(self._sending.discard)

    def _log_failure(self, t: _Task) -> None:
        """Log the failure of a task nobody waits for."""
        if t.exception is not None:
            self._lg.warning(
                "task failed",
                extra={"task_id": t.id, "task_name": t.name, "exception": t.exception},
            )

    # -- stop ---------------------------------------------------------------

    def stop(self, timeout: float | None = None) -> None:
        """Stop every task's token, then the loop, which cancels the tasks on
        it; then wait for the tasks on threads and in processes. All of it
        takes at most *timeout* seconds, the config's stop_timeout if None:
        the loop, the thread and the process tasks share the one budget. A
        thread task still running then is logged and left, as a thread cannot
        be killed. Process tasks still running then are ended by force, on top
        of *timeout*: every child is sent SIGTERM and given the config's grace,
        then every survivor SIGKILL and the grace again; one still running
        after that is logged. rt-io stops last, in what is left of the
        budget, or IO_STOP_FLOOR seconds once it is spent. The tasks keep
        their outcomes, to be waited for.

        Raises:
            RuntimeError: If called on the runtime's loop thread.
            BaseException: On the main thread, a KeyboardInterrupt or exit a
                token's stop callback raised, once every token is stopped and
                the shutdown is done.
        """
        if self._host.on_loop_thread():
            raise RuntimeError("Runtime.stop() on the loop thread would block it")
        if timeout is None:
            timeout = self._config.stop_timeout
        deadline = time.monotonic() + timeout
        with self._lock:
            if not self._started_runtime or self._closing:
                return
            self._closing = True
            running = list(self._tasks.values())
        atexit.unregister(self._atexit_stop)
        interrupt: BaseException | None = None
        try:
            interrupt = self._stop_tokens(running)
        finally:
            # A second stop() returns at once: the shutdown runs whatever
            # the stops raised
            self._shut_down(running, deadline, timeout)
        if interrupt is not None:
            try:
                raise interrupt
            finally:
                del interrupt  # its traceback holds this frame

    def _stop_tokens(self, running: list[_Task]) -> BaseException | None:
        """Stop the root's token, then each of *running*'s own: a task spawned
        by another runtime's task derives from that task's token, outside the
        root's tree. Ctrl-C out of one stop (a callback's, on the main thread)
        skips none of the others; the first is returned, for stop() to raise
        once the shutdown is done."""
        interrupt: BaseException | None = None
        for token in [self._root, *(t.token for t in running)]:
            try:
                token.stop()
            except BaseException as e:
                interrupt = interrupt or e
        return interrupt

    def _shut_down(self, running: list[_Task], deadline: float, timeout: float) -> None:
        """Stop the loop, wait for the *running* tasks until *deadline*, log
        those still running, and stop rt-io last: a process task's run ends
        its link there, its child gone; one still running has its link
        closed under it. rt-io is stopped however the waits end: a second
        stop() returns at once, so nothing else would. It gets what is left
        of the budget, at least IO_STOP_FLOOR; so does the relay, after it,
        for the children's records rt-io delivered. A child's runtime leaves
        rt-io to the child, which sends its outcome there after."""
        try:
            self._host.stop(max(0.0, deadline - time.monotonic()))
            for t in self._still_running(running, deadline):
                self._lg.warning(
                    "task did not end in time",
                    extra={"task_id": t.id, "task_name": t.name, "timeout": timeout},
                )
        finally:
            try:
                if self._io is not None and self._ids is None:
                    self._io.stop(max(IO_STOP_FLOOR, deadline - time.monotonic()))
            finally:
                self._relay.close(max(IO_STOP_FLOOR, deadline - time.monotonic()))

    def _still_running(self, tasks: list[_Task], deadline: float) -> list[_Task]:
        """The *tasks* still running once the loop has stopped and the killable
        ones have been ended by force (_escalate())."""
        late = self._overdue(tasks, deadline)
        grace = self._config.process.grace
        killable = _escalate([t for t in late if t.killable], grace)
        return [t for t in late if not t.killable] + killable

    def _overdue(self, tasks: list[_Task], deadline: float) -> list[_Task]:
        """The *tasks* still running at *deadline*. A thread or process task is
        waited for until then; a loop task only checked, as the loop's stop had
        its time already. A task stopping the runtime does not wait for
        itself."""
        late = []
        for t in tasks:
            if _in_task(t):
                continue
            if isinstance(t, _LoopTask):
                ended = not t.is_running()
            else:
                ended = t.join(max(0.0, deadline - time.monotonic()))
            if not ended:
                late.append(t)
        return late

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
        """Stop the runtime."""
        self.stop()


class _ChildRuntime:
    """What a process task's child spawns on: a Runtime of the child's own,
    made with the root's *config* on the first spawn, on the child's rt-io,
    its tasks' ids from the root's ranges. Made once by each runtime, pickled
    to every child with the config alone: the rest is the child's."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()  # guards everything below
        self._parts: tuple[Logger, IO] | None = None  # set by open()
        self._runtime: Runtime | None = None  # made by the first spawn
        self._stopped = False

    def __reduce__(self) -> tuple[type[_ChildRuntime], tuple[Config]]:
        """Pickled as its config: the lock, the logger and rt-io are the
        child's."""
        return (_ChildRuntime, (self._config,))

    def open(self, lg: Logger, io: IO) -> None:
        """In the child, before its call: the runtime's logger as carried
        over, and the child's rt-io."""
        self._parts = (lg, io)

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        token: StopToken | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        """Runtime.spawn() on the child's runtime, made on the first."""
        return self._running().spawn(
            fn,
            *args,
            name=name,
            token=token,
            done=done,
            process=process,
            derive_lg=derive_lg,
        )

    def _running(self) -> Runtime:
        """The child's runtime, made now if this is the first spawn.

        Raises:
            RuntimeError: Once the child's call has ended (stop()).
        """
        with self._lock:
            if self._stopped:
                raise RuntimeError("runtime is not running")
            if self._runtime is None:
                assert self._parts is not None  # open() comes before the call
                lg, io = self._parts
                ids = TaskIds(self._config.process.task_ids)
                self._runtime = Runtime._in_child(lg, self._config, io, ids)
            return self._runtime

    def stop(self) -> None:
        """At the end of the child's call: stop its runtime, if one was made,
        and wait for its tasks, the config's stop_timeout at most."""
        with self._lock:
            self._stopped = True
            runtime = self._runtime
        if runtime is not None:
            runtime.stop()


def _resolve(future: asyncio.Future[None]) -> None:
    """On its loop: resolve *future*, unless a cancel or timeout ended it."""
    if not future.done():
        future.set_result(None)


def _outcome(t: _Task) -> Any:
    """What *t*, ended, returned; or raise its error. What its call raised is
    raised from the task's own traceback each time, as asyncio.Future does:
    raised again as is, it would collect every wait's frames."""
    if t.exception is not None:
        raise t.exception.with_traceback(t.exception_tb)
    error = _error(t)
    if error is not None:
        raise error
    return t.result


def _error(t: _Task) -> BaseException | None:
    """How *t* ended, as an error: what its call raised, StoppedError if its
    stop ended it without a result, None if it returned."""
    if t.exception is not None:
        return t.exception
    if t.stopped:
        return StoppedError(f"task {t.id} was stopped")
    return None


def _escalate(late: list[_Task], grace: float) -> list[_Task]:
    """Terminate every one of *late*, killable tasks, then wait for them, all
    against one deadline *grace* seconds away; kill the survivors and wait for
    them the same way. No task's wait delays another's signal.

    Returns:
        The tasks still running after the kill's grace.
    """
    for end in (operator.methodcaller("terminate"), operator.methodcaller("kill")):
        if not late:
            break
        for t in late:
            end(t)
        deadline = time.monotonic() + grace
        late = [t for t in late if not t.join(max(0.0, deadline - time.monotonic()))]
    return late


def process_context() -> BaseContext:
    """The multiprocessing context of the default start method, forkserver,
    for what is shared with a child before any Runtime exists: a queue, event
    or value made from it works in a child of either method a runtime may use,
    spawn too; one from the fork context does not."""
    return mp.get_context(DEFAULT_CONFIG.process.method)


def _terminate_late(io: IO, t: _Task, grace: float) -> None:
    """On rt-io: terminate *t*, which outlived its stop's timeout, and kill
    it *grace* seconds later if it outlives that too."""
    if not t.ended:
        t.terminate()
        io.call_at(time.monotonic() + grace, functools.partial(_kill_late, t))


def _kill_late(t: _Task) -> None:
    """On rt-io: kill *t*, which outlived its SIGTERM's grace."""
    if not t.ended:
        t.kill()


def _async_callable(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes something only a loop can run: a coroutine
    function or an async generator function, or an object whose __call__ is
    one."""

    def is_async(f: object) -> bool:
        return inspect.iscoroutinefunction(f) or inspect.isasyncgenfunction(f)

    if is_async(fn):
        return True
    call = getattr(type(fn), "__call__", None)
    return not inspect.isfunction(fn) and is_async(call)


def _task_name(name: object) -> str | None:
    """spawn()'s *name* as a plain str: bypassing a subclass's own __str__,
    whose formatting or pickling could fail on the loop, a process channel or
    in a child,
    where the caller never sees it. A StrEnum becomes its value.

    Raises:
        TypeError: If *name* is not a string or None.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        raise TypeError(f"task name must be a string, not {type(name).__name__}")
    return str.__str__(name)


def _lg_suffix(suffix: object) -> str | None:
    """spawn()'s *derive_lg* as a plain str, as *name* is (_task_name()): it
    is pickled to a process task's child too.

    Raises:
        TypeError: If *suffix* is not a string or None.
        ValueError: If it is empty: the derived logger would be named as the
            runtime's, with a trailing slash.
    """
    if suffix is None:
        return None
    if not isinstance(suffix, str):
        raise TypeError(f"derive_lg must be a string, not {type(suffix).__name__}")
    plain = str.__str__(suffix)  # checked as what it becomes, not as its class says
    if not plain:
        raise ValueError("derive_lg must not be empty")
    return plain


def _snapshot(end: TaskDone) -> TaskDone:
    """A copy of *end*, as a process channel stores one: pickled and
    unpickled now, so what is sent later is the result as it was. One that
    cannot be is a TaskDone with a RuntimeError naming why, in place of its
    result and error: the runtime sends it, so there is no caller to raise to,
    and the end would never arrive. Costs a round trip, once per task."""
    try:
        copy: TaskDone = _copied(end)
    except Exception as e:
        error = RuntimeError(f"task {end.task_id} ended unpicklable: {e!r}")
        return TaskDone(end.task_id, end.name, None, error)
    return copy


async def _asend(chan: Chan[Any], value: Any) -> None:
    """Send *value* once *chan* has room; dropped if it is closed meanwhile."""
    with contextlib.suppress(ClosedError):
        await chan.asend(value)
