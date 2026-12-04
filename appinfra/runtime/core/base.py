# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every runtime is, the root's (Runtime) and a process task's child's
(_InChildRuntime): it spawns tasks on its event loop or on threads of their
own, reports their ends, and stops them."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import threading
import time
from collections.abc import Callable
from typing import Any

from ...log import Logger, LoggerFactory
from ..chan import Chan, ClosedError
from ..chan.proxy import _ChanProxy
from ..config import Config
from ..current import _current_token
from ..io import IO
from ..relay import relay
from ..stop import StopToken
from ..until import _until
from .args import (
    _async_callable,
    _lg_suffix,
    _makes_async_gen,
    _makes_coroutine,
    _task_name,
)
from .ends import _asend, _error, _noop, _outcome, _snapshot
from .loop import LoopHost, _LoopTask
from .shutdown import IO_STOP_FLOOR, _still_running, _terminate_late, _unjoined
from .task import Task, TaskDone, TaskStopError, _in_task, _Task
from .thread import _ThreadTask

# Seconds flush() gives a hard-stopped task to end: a killed process is reaped,
# an interruption or TaskKilled lands, well within it. One still running then
# intercepted its hard stop, or sits in a blocking call
KILL_SETTLE = 1.0


class _Wake:
    """The wake of a wait for a task's end (``await task``, ajoin()), kept
    with the task's end hooks and told apart from them by its type: a hook is
    called before the task is marked ended, a wake after."""

    __slots__ = ("_fn",)

    def __init__(self, fn: Callable[[], None]) -> None:
        """The wake calling *fn*."""
        self._fn = fn

    def __call__(self) -> None:
        """Wake the wait."""
        self._fn()


class _Runtime:
    """A runtime, as the root's and a child's share it. What differs is in
    the overrides: where a task's id comes from (_reserved_id()), whether
    it starts process tasks (_task_for()), and what it owns besides its
    tasks (_on_close(), _stop_io())."""

    def __init__(self, lg: Logger, config: Config) -> None:
        """A runtime not yet running, configured by *config*: how its process
        tasks start and are forced to end, and how long stop() waits."""
        self._lg = lg
        self._config = config
        self._host = LoopHost()
        # The process's rt-io for this runtime's links: the root's makes and
        # stops it, a child's is the child's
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

    @property
    def config(self) -> Config:
        """What the runtime is configured with."""
        return self._config

    @property
    def lg(self) -> Logger:
        """The runtime's logger: its tasks log through it, or through one
        derived from it with spawn(derive_lg=...)."""
        return self._lg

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
                On a closed channel the end is dropped. A channel homed in
                another process, through its proxy here, gets the end as it
                was when the task ended; one that cannot be pickled and
                unpickled again is sent with a RuntimeError naming why, in
                place of its result and error.
            process: Call *fn* in a child process, started with the runtime's
                configured start method (``forkserver`` unless its Config says
                ``spawn``): *fn* and *args* are pickled, so *fn* is defined at
                module level, and process creation goes under ``if __name__ ==
                "__main__":``. Its result or exception comes back pickled; an
                exception carries the child's traceback as a note, which a
                done channel in another process keeps. The child starts with
                a fresh context: it does not see the spawner's contextvars;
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
        """Refuse a process task this runtime cannot start; the new task's id
        if it is taken before spawn() holds the lock, else None: the lock's
        counter gives it.

        Raises:
            TypeError: If *fn* is an async generator function, whose call
                gives no result to end with; or if *process* is asked for an
                async function.
        """
        if _makes_async_gen(fn):
            raise TypeError(
                "an async generator function has no result to wait for: "
                "iterate it in a coroutine function"
            )
        if process and _async_callable(fn):
            raise TypeError("an async function runs on the loop, not in a process")
        return None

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
        """The task that calls *fn*: on the loop if its call makes a coroutine
        (a coroutine function, or an object whose __call__ is one), else on a
        thread. It logs through the runtime's logger, or one derived with
        *derive_lg*. A runtime that starts processes overrides this."""
        assert not process, "refused by _reserved_id()"
        lg = (
            self._lg if derive_lg is None else LoggerFactory.derive(self._lg, derive_lg)
        )
        if _makes_coroutine(fn):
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
        """Task.wait(): block until *t* has ended, then its outcome."""
        if not self._block(t, self._check_wait(t, outcome=True), timeout):
            raise TimeoutError(f"task {t.id} is still running")
        return _outcome(t)

    def _join(self, t: _Task, timeout: float | None) -> bool:
        """Task.join(): block until *t* has ended; False if it is still
        running after *timeout*. Its outcome is not looked at."""
        return self._block(t, self._check_wait(t, outcome=False), timeout)

    def _check_wait(self, t: _Task, *, outcome: bool) -> bool:
        """Whether *t* has ended, for a wait about to begin. Refused in *t*'s
        own context: its own thread, or a worker it handed its context to
        (asyncio.to_thread()), which *t* waits for in turn. A wait for its
        *outcome* is refused once *t* is detached: that went to its done Chan
        or the log."""
        if _in_task(t):
            raise RuntimeError(f"task {t.id} cannot wait for itself")
        with self._lock:
            if outcome and t.detached:
                raise RuntimeError(f"task {t.id} is detached")
            # Its outcome is settled once the end is recorded, though its
            # thread may not have run its last line yet: no wait for it then
            return t.ended

    def _block(self, t: _Task, ended: bool, timeout: float | None) -> bool:
        """Block up to *timeout* seconds until *t* has ended, unless it has
        *ended* already; False if it is still running then."""
        if ended:
            return True
        if timeout == 0:
            return False  # Nothing to wait for: allowed on the loop as well
        # For both kinds: joining a thread blocks the loop as much as an
        # Event.wait() on it does. An ended task can still be collected
        if self._host.on_loop_thread():
            raise RuntimeError(f"waiting for task {t.id} on the loop would block it")
        return t.join(timeout)

    async def _await(self, t: _Task) -> Any:
        """``await task``: as _wait(), on the caller's loop."""
        self._check_wait(t, outcome=True)
        await self._until_ended(t, None)
        return _outcome(t)

    async def _ajoin(self, t: _Task, timeout: float | None) -> bool:
        """``await task.ajoin()``: as _join(), on the caller's loop."""
        self._check_wait(t, outcome=False)
        return await self._until_ended(t, timeout)

    async def _until_ended(self, t: _Task, timeout: float | None) -> bool:
        """Await on the caller's loop until *t* has ended, which a wake from
        _on_end() resumes, or *timeout* seconds have passed; False then.
        Cancelled, it leaves no wake behind."""
        # t.ended is read without the lock: set once, under it, and never
        # cleared. One that ends right after the first read is caught by
        # _wake_when_ended(), which wakes at once
        return await _until(
            functools.partial(self._wake_when_ended, t), lambda: t.ended, timeout
        )

    def _wake_when_ended(
        self, t: _Task, wake: Callable[[], None]
    ) -> Callable[[], None]:
        """Call *wake*, a wait's, once *t* is marked ended: after the hooks
        of _when_ended(), so that a wait resumes to all they did. At once if
        it has ended already. Returns what unregisters it."""
        return self._at_end(t, _Wake(wake))

    def _when_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Task._when_ended(): call *fn* as *t* ends, from _on_end(), before
        it is marked ended; at once, on the caller's thread, if it has ended
        already. One registered while the hooks are called comes after them.

        Returns:
            A function that unregisters *fn*; it does nothing once *fn* was
            called, and calling it twice is harmless.
        """
        return self._at_end(t, fn)

    def _at_end(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Register *fn*, a hook or a _Wake, for *t*'s end; called at once if
        *t* has ended. Returns what unregisters it."""
        with self._lock:
            if not t.ended:
                if t.wakes is None:
                    t.wakes = []
                t.wakes.append(fn)
                return functools.partial(self._forget_wake, t, fn)
        fn()
        return _noop

    def _forget_wake(self, t: _Task, fn: Callable[[], None]) -> None:
        """Unregister *fn* from *t*'s end, if it is still registered."""
        with self._lock:
            if t.wakes is not None and fn in t.wakes:
                t.wakes.remove(fn)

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

    # -- a task's end -------------------------------------------------------

    def _on_end(self, t: _Task) -> None:
        """Once *t*'s call has ended: forget it, call the hooks registered
        for its end (_when_ended()) in the order registered, mark it ended,
        wake the waits for it, then, if it is detached, send its end on its
        *done*, or log its failure if it has none."""
        with self._lock:
            self._tasks.pop(t.id, None)
        wakes, detached = self._end_after_hooks(t)
        for wake in wakes:
            self._call_end_hook(t, wake)
        if not detached:
            return
        if t.done_chan is None:
            self._log_failure(t)
            return
        self._send_done(t.done_chan, TaskDone(t.id, t.name, t.result, _error(t)))

    def _end_after_hooks(self, t: _Task) -> tuple[list[_Wake], bool]:
        """Call *t*'s hooks, then mark it ended: join(), wait() and alive()
        report the end only once the hooks have run, so whoever sees it sees
        what they did (a Pool's slot given back). A hook registered meanwhile
        is called here too, after those before it; the flag is set under the
        lock that found none left.

        Returns:
            The wakes of the waits for *t*, to call now that it is marked
            ended, and whether it is detached.
        """
        wakes: list[_Wake] = []
        while True:
            with self._lock:
                entries, t.wakes = t.wakes, None
                if not entries:
                    t.ended = True
                    return wakes, t.detached
            for entry in entries:
                if isinstance(entry, _Wake):
                    wakes.append(entry)
                else:
                    self._call_end_hook(t, entry)

    def _call_end_hook(self, t: _Task, fn: Callable[[], None]) -> None:
        """Call *fn*, registered for *t*'s end. It must not raise; one that
        does is logged, so the end still reaches the functions after it and
        the done Chan."""
        try:
            fn()
        except Exception as e:
            self._lg.warning(
                "task end hook failed",
                extra={"task_id": t.id, "task_name": t.name, "exception": e},
            )

    def _send_done(self, chan: Chan[TaskDone], end: TaskDone) -> None:
        """Send *end* without waiting, on the ending task's thread or the
        loop's: neither may block on a receiver. A full channel gets it from
        the loop, once it has room. A proxy gets a snapshot of it, taken now:
        the end crosses to another process, sent later, the result would go as
        another thread had changed it since, and one that cannot be pickled
        would never arrive. A proxy sends only from the loop: its send is a
        call to the channel's home, which the ending thread would wait on, and
        the loop must not."""
        if isinstance(chan, _ChanProxy):
            self._send_on_loop(chan, _snapshot(end))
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

    # -- flush --------------------------------------------------------------

    def flush(self, timeout: float | None = None) -> None:
        """Wait up to *timeout* seconds, the config's stop_timeout if None,
        for the tasks that were told to stop (their token is stopped), then
        hard-stop those still running, as Task.kill() does. The timeout
        counts from the call; with 0 they are hard-stopped at once. A task
        that ended on its hard stop is logged as a warning. One still running
        KILL_SETTLE seconds after it is raised for. Tasks not told to stop
        are left alone.

        Raises:
            TaskStopError: Naming the tasks their hard stop did not end.
            ValueError: If *timeout* is negative.
            RuntimeError: If called on the runtime's loop thread.
        """
        if self._host.on_loop_thread():
            raise RuntimeError("Runtime.flush() on the loop thread would block it")
        if timeout is None:
            timeout = self._config.stop_timeout
        if timeout < 0:
            raise ValueError(f"timeout must not be negative: {timeout}")
        with self._lock:
            told = [t for t in self._tasks.values() if t.token.is_set()]
        self._raise_for(self._flush(told, time.monotonic() + timeout))

    def _flush(self, told: list[_Task], deadline: float) -> list[_Task]:
        """Wait until *deadline* for *told*, tasks told to stop, hard-stop
        those still running and log each that ended on it.

        Returns:
            The tasks still running KILL_SETTLE seconds after their hard stop.
        """
        late = _unjoined(told, deadline)
        for t in late:
            t.hard_stop()
        left = _unjoined(late, time.monotonic() + KILL_SETTLE)
        for t in late:
            if t not in left:
                self._lg.warning(
                    "task ended by its hard stop",
                    extra={"task_id": t.id, "task_name": t.name},
                )
        return left

    def _raise_for(self, left: list[_Task]) -> None:
        """Raise TaskStopError for *left*, tasks their hard stop did not end,
        if there are any."""
        if left:
            raise TaskStopError(tuple(Task._of(self, t) for t in left))

    # -- shutdown -----------------------------------------------------------

    def shutdown(self, timeout: float | None = None) -> None:
        """Tell every task to stop, flush them as flush(*timeout*) does, and
        close the runtime: its loop, then rt-io. A process task still running
        at the timeout is sent SIGKILL at once. The runtime is closed whatever
        the tasks did; a second shutdown() returns at once. The tasks keep
        their outcomes, to be waited for.

        Raises:
            TaskStopError: Naming the tasks their hard stop did not end.
            ValueError: If *timeout* is negative.
            RuntimeError: If called on the runtime's loop thread.
            BaseException: On the main thread, a KeyboardInterrupt or exit a
                token's stop callback raised, once the shutdown is done.
        """
        self._raise_for(self._shutdown(timeout))

    def _shutdown(self, timeout: float | None) -> list[_Task]:
        """shutdown(), returning the tasks their hard stop did not end
        instead of raising for them."""
        if self._host.on_loop_thread():
            raise RuntimeError("Runtime.shutdown() on the loop thread would block it")
        if timeout is None:
            timeout = self._config.stop_timeout
        if timeout < 0:
            raise ValueError(f"timeout must not be negative: {timeout}")
        deadline = time.monotonic() + timeout
        with self._lock:
            if not self._started_runtime or self._closing:
                return []
            self._closing = True
            running = list(self._tasks.values())
        self._on_close()
        interrupt: BaseException | None = None
        left: list[_Task] = []
        try:
            interrupt = self._stop_tokens(running)
            left = self._flush(running, deadline)
        finally:
            # A second shutdown() returns at once: the runtime is closed
            # whatever the stops and the flush raised
            self._close(deadline)
        if interrupt is not None:
            try:
                raise interrupt
            finally:
                del interrupt  # its traceback holds this frame
        return left

    def _close(self, deadline: float) -> None:
        """Stop the loop, then rt-io (_stop_io()), then the relay, which gets
        what is left of the budget until *deadline*, at least IO_STOP_FLOOR,
        for the children's records rt-io delivered. Each is stopped however
        the one before it ended."""
        try:
            self._host.stop(max(0.0, deadline - time.monotonic()))
        finally:
            try:
                self._stop_io(deadline)
            finally:
                self._relay.close(max(IO_STOP_FLOOR, deadline - time.monotonic()))

    def _shutdown_logging(self) -> None:
        """shutdown() where another error is on its way out and must stay
        the one raised: a task its hard stop did not end is logged."""
        for t in self._shutdown(None):
            self._lg.warning(
                "task did not stop", extra={"task_id": t.id, "task_name": t.name}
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
        self._on_close()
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

    def _on_close(self) -> None:
        """stop() has begun, once: what the runtime holds besides its tasks
        lets go of it. Nothing here."""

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
        those still running, and stop rt-io last (_stop_io()): a process
        task's run ends its link there, its child gone; one still running has
        its link closed under it. rt-io is stopped however the waits end: a
        second stop() returns at once, so nothing else would. The relay gets
        what is left of the budget after it, at least IO_STOP_FLOOR, for the
        children's records rt-io delivered."""
        try:
            self._host.stop(max(0.0, deadline - time.monotonic()))
            grace = self._config.process.grace
            for t in _still_running(running, deadline, grace):
                self._lg.warning(
                    "task did not end in time",
                    extra={"task_id": t.id, "task_name": t.name, "timeout": timeout},
                )
        finally:
            try:
                self._stop_io(deadline)
            finally:
                self._relay.close(max(IO_STOP_FLOOR, deadline - time.monotonic()))

    def _stop_io(self, deadline: float) -> None:
        """Stop rt-io, if this runtime owns it, in what is left of the budget
        until *deadline*. A child's runtime leaves rt-io to the child, which
        sends its outcome there after: nothing here."""
