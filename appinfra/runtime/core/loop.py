# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's event loop, on a thread of its own (LoopHost), and the tasks
whose calls run on it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ..errors import StoppedError
from ..stop import StopToken
from .task import TaskKind, _label, _past_own_frames, _running, _Task
from .uninterrupted import is_uninterrupted

# Prefixed, as the stdlib names the threads it creates: a thread dump shows whose it is
THREAD_NAME = "appinfra-rt-loop"


class LoopHost:
    """The runtime's event loop, on a thread of its own, shared by every async
    task, so one waiting on an await holds no thread. The thread starts with
    the first callback scheduled: a runtime that runs no async task has none.
    Once stop() begins, the host takes no new tasks; it cancels the tasks still
    running and lets them finish before the loop closes. The runtime stops
    every task's token first.
    """

    def __init__(self) -> None:
        """A host not yet started."""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        # Orders _schedule() against stop(): what is scheduled before stop()
        # begins runs before the loop stops, so its shutdown sees the task
        self._lock = threading.Lock()
        self._closing = False

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """The running loop.

        Raises:
            RuntimeError: Before start() or after stop().
        """
        if self._loop is None or self._thread is None or not self._thread.is_alive():
            raise RuntimeError("runtime loop is not running")
        return self._loop

    def on_loop_thread(self) -> bool:
        """True when called from the loop's own thread."""
        return self._thread is not None and threading.current_thread() is self._thread

    def _schedule(self, callback: Callable[[], object]) -> None:
        """Run *callback* on the loop soon, starting the loop's thread if this
        is the first.

        Raises:
            RuntimeError: If stop() has begun.
        """
        with self._lock:
            if self._closing:
                raise RuntimeError("runtime loop is stopping")
            if self._thread is None:
                self.start()
            self.loop.call_soon_threadsafe(callback)

    def start(self) -> None:
        """Start the loop on its own thread; once. _schedule() calls it for the
        first callback."""
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._serve, args=(self._loop,), name=THREAD_NAME, daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the loop: cancel the tasks still running, let them finish, and
        wait up to *timeout* seconds for the thread to end. If it is still
        ending then, the host stays closed to new tasks, and a later stop()
        waits for it again.

        Raises:
            RuntimeError: If called from the loop's own thread.
        """
        # Under the lock: _schedule() starts the thread under it, so a first
        # callback is either seen here, and its loop stopped, or refused
        with self._lock:
            if self._thread is None or self._loop is None:
                self._closing = True  # never started: none starts after
                return
        if self.on_loop_thread():
            raise RuntimeError(
                "stopping the runtime loop on its own thread would block it"
            )
        with self._lock:
            if not self._closing:
                self._closing = True
                self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout)
        if self._thread.is_alive():
            return
        self._thread = None
        self._loop = None

    def _serve(self, loop: asyncio.AbstractEventLoop) -> None:
        """Thread target: run *loop* until stop(), then end its tasks, as
        asyncio.run() does, and close it."""
        asyncio.set_event_loop(loop)
        try:
            _resumed(loop.run_forever, lambda: self._after_exit(loop))
            tasks = asyncio.all_tasks(loop)
            for task in tasks:
                task.cancel()
            gathered = asyncio.gather(*tasks, return_exceptions=True)
            # Ends once everything gathered has: resumed until then
            _resumed(lambda: loop.run_until_complete(gathered), lambda: None)
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()

    def _after_exit(self, loop: asyncio.AbstractEventLoop) -> None:
        """Before the run of *loop* until stop() resumes after an exit. An exit
        leaves an iteration partway: run_forever() forgets a stop run in it,
        and a stop queued behind it has not run. Once stop() has begun, the
        loop is stopped again, so the resumed run ends after one iteration,
        which runs a stop still queued: one left for the run that waits for
        the cancelled tasks would end it before they finish. Read under the
        lock, which stop() queues its stop under."""
        with self._lock:
            closing = self._closing
        if closing:
            loop.stop()


def _resumed(run: Callable[[], object], before_resume: Callable[[], None]) -> None:
    """*run*, a run of the loop, resumed when a task's SystemExit or
    KeyboardInterrupt comes out of it, after *before_resume*(). asyncio
    records the exit as that task's outcome, then re-raises it from the
    loop, which would end every other task with it; the task's own end is
    already scheduled on the loop."""
    while True:
        try:
            run()
            return
        except (SystemExit, KeyboardInterrupt):
            before_resume()


class _LoopTask(_Task):
    """Runs an async function as a task on a LoopHost's loop, so one waiting on
    an await holds no thread. A stop of its token, from cancel() or from the
    token it derives from, raises CancelledError at the await it is parked
    on, once: a stop is a cancel. An @uninterrupted function is not
    cancelled: it has its token alone."""

    __slots__ = (
        "_host",
        "_aio",
        "_finished",
        "_waiters",
        "_token_only",
        "_cancel_sent",
        "killed",
    )

    stop_signals = (asyncio.CancelledError, StoppedError)

    kind = TaskKind.LOOP

    def __init__(
        self,
        lg: Logger,
        on_end: Callable[[_Task], None],
        host: LoopHost,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        token: StopToken,
    ) -> None:
        """Initialize task on *host*'s loop; see _Task for the rest."""
        super().__init__(lg, on_end, task_id, name, fn, args, token)
        self._host = host
        # Read here: the function is let go of as it is called
        self._token_only = is_uninterrupted(fn)
        # Set on the loop by the one cancel the asyncio task gets (_cancel())
        self._cancel_sent = False
        self.killed = False  # set by hard_stop(), for was_killed()
        # Held here: the loop keeps only a weak reference to a task
        self._aio: asyncio.Task[None] | None = None
        self._finished = False
        # Events of join() calls waiting for the task to end; loop thread only
        self._waiters: list[threading.Event] | None = None

    def launch(self) -> None:
        """Schedule the task's creation on the loop.

        Raises:
            RuntimeError: If the host is not running, or is stopping.
        """
        self._host._schedule(self._spawn)

    def _spawn(self) -> None:
        """Make the call's coroutine the asyncio task, in the task's context;
        called on the loop. A task whose token is stopped by then skips the
        call. _finish() runs when the asyncio task ends, however it ends: also
        when cancelled before its first step, when the call never runs. No
        coroutine of the runtime's wraps the call: a parked task holds the
        call's frame alone."""
        if self.token.is_set():
            self.stopped = True
            self._ended_on_loop()
            return
        try:
            coro = self._coroutine()
        except BaseException as e:  # Calling the function made no coroutine
            self._raised(e)
            self._ended_on_loop()
            return
        loop = asyncio.get_running_loop()
        # Queued before the task's first step, so it runs right before it
        loop.call_soon(self._check_start, context=self._context)
        aio = loop.create_task(
            coro, name=_label(self.id, self.name), context=self._context
        )
        # In the task's context: without one, asyncio copies the loop's for it
        aio.add_done_callback(self._finish, context=self._context)
        self._aio = aio
        if not self._token_only:
            self.token._watch(self)

    def _token_stopped(self) -> None:
        """The token was stopped, on the thread that stopped it: cancel the
        asyncio task on the loop (_cancel(), which does so once)."""
        # RuntimeError: LoopHost.loop raises it while the loop's thread is
        # not alive. That is a host that stopped, whose shutdown ended the
        # task, and a forked child, where only the forking thread exists:
        # nothing is scheduled there, and nothing reaches the parent's loop
        with contextlib.suppress(RuntimeError):
            self._host.loop.call_soon_threadsafe(self._cancel)

    def _check_start(self) -> None:
        """On the loop, right before the task's first step: cancel the task if
        its token was stopped since _spawn(), as a parent that returns right
        after spawning stops it. A task cancelled before its first step never
        calls its function, and is recorded as a stop. An @uninterrupted
        function is skipped the same way: it has not begun anything."""
        if self.token.is_set() and self._aio is not None:
            self._aio.cancel()

    def _coroutine(self) -> Any:
        """The call's coroutine; its frame holds the function's arguments,
        and this one's frame, gone once it returns, the function and them."""
        fn, args = self._take_call()
        return fn(*args)

    def _finish(self, aio: asyncio.Task[Any]) -> None:
        """On the loop, once the asyncio task has ended: record how the call
        ended, end the task and wake the join() calls waiting for it."""
        self._aio = None
        self.token._unwatch(self)  # Before the end stops the token itself
        self._record(aio)
        self._ended_on_loop()

    def _record(self, aio: asyncio.Task[Any]) -> None:
        """Record the outcome of *aio*, as _raised() does for a call that
        raised. It runs after the call ended, behind what was scheduled
        before, which may stop the token: a cancelled task is told apart by
        asyncio's record of it instead. One cancelled by cancel() or the
        host's shutdown, asked to cancel once its token was stopped, is a
        stop; one whose call raised CancelledError on its own, never asked
        to, is a failure. A StoppedError the call raises is still read
        against the token here, not when it was raised: no frame of the
        runtime's wraps the call. The runtime raises it only on a stopped
        token; a call raising it on a running one, with a stop landing before
        this runs, is recorded as a stop."""
        if aio.cancelled():
            if aio.cancelling() and self.token.is_set():
                self.stopped = True
                return
            try:
                aio.result()
            except asyncio.CancelledError as e:
                self.exception, self.exception_tb = e, _past_own_frames(e, self)
            return
        error = aio.exception()
        if error is None:
            self.result = aio.result()
        else:
            self._raised(error)

    def _ended_on_loop(self) -> None:
        """On the loop, once the call has ended or was skipped: end the task
        and wake the join() calls waiting for it."""
        waiters, self._waiters = self._waiters, None
        self._end()
        # Last, so the outcome is settled before is_running() reports the end
        self._finished = True
        for waiter in waiters or ():
            waiter.set()

    def cancel(self) -> None:
        """Stop the task's token, which cancels it on the loop
        (_token_stopped()) unless its function is @uninterrupted. A task not
        begun yet sees the token and skips the call. The cancel is scheduled
        here as well as by the stop: Ctrl-C that lands in the stop once the
        token is stopped reaches the caller after the cancel is scheduled.
        One that lands before has stopped nothing, and the task runs on
        until it is cancelled again. A stop through the token this one
        derives from has no such second path: an interrupt that cuts it
        short leaves the task to the runtime's stop."""
        try:
            self.token.stop()
        finally:
            # Only once the token is stopped: a cancel on a running token is
            # recorded as the function's own CancelledError (_record())
            if not self._token_only and self.token.is_set():
                self._token_stopped()

    def _cancel(self) -> None:
        """On the loop: cancel the asyncio task, if it is still running, the
        first time only. A task is asked more than once, by cancel() and by
        its token's stop: the function's handling of the cancel is not
        itself cancelled by the second."""
        if self._aio is not None and not self._cancel_sent:
            self._cancel_sent = True
            self._aio.cancel()

    def hard_stop(self) -> None:
        """Stop the task's token and cancel the asyncio task on the loop,
        whatever its function is marked as and whether it was cancelled
        before: the interruption lands where it awaits now. *killed* says so
        from then on (was_killed()), to a function that passes its stop on."""
        self.killed = True
        try:
            self.token.stop()
        finally:  # whatever the stop raises: a callback's Ctrl-C
            with contextlib.suppress(RuntimeError):  # as in _token_stopped()
                self._host.loop.call_soon_threadsafe(self._interrupt)

    def _interrupt(self) -> None:
        """On the loop: cancel the asyncio task, if it is still running."""
        if self._aio is not None:
            self._cancel_sent = True
            self._aio.cancel()

    def join(self, timeout: float | None = None) -> bool:
        """Block up to *timeout* seconds for the task to end.

        Raises:
            RuntimeError: If called on the loop thread while the task runs,
                which the wait would block.
        """
        if not self.is_running():
            return True
        if self._host.on_loop_thread():
            raise RuntimeError(f"waiting for task {self.id} on the loop would block it")
        ended = threading.Event()
        try:
            self._host.loop.call_soon_threadsafe(self._watch, ended)
        except RuntimeError:
            return True  # Host stopped: its shutdown ended the task
        if ended.wait(timeout):
            return True
        # Timed out: drop the registration, or every poll would leave one
        with contextlib.suppress(RuntimeError):  # Host stopped: nothing to drop
            self._host.loop.call_soon_threadsafe(self._unwatch, ended)
        return False

    def _watch(self, ended: threading.Event) -> None:
        """On the loop: set *ended* once the task has ended."""
        if not self.is_running():
            ended.set()
            return
        if self._waiters is None:
            self._waiters = []
        self._waiters.append(ended)

    def _unwatch(self, ended: threading.Event) -> None:
        """On the loop: forget *ended*, whose wait timed out; once the task has
        ended, _finish() has cleared the list already."""
        if self._waiters is not None and ended in self._waiters:
            self._waiters.remove(ended)

    def is_running(self) -> bool:
        """True until the asyncio task has ended."""
        return not self._finished


def was_killed() -> bool:
    """True if the loop task the caller runs in was hard-stopped: the
    interruption it sees is a kill's, not a cancel's. For a function that
    passes its stop on to what it stands for, as a Scheduler job's Task does
    to its worker."""
    running = _running()
    task = None if running is None else running.task()
    return isinstance(task, _LoopTask) and task.killed
