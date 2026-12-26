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
from ..chan.stop import StopSignal
from ..errors import StoppedError
from . import calls
from .callables import _on_sync_lane
from .kind import TaskKind
from .task import _label, _past_own_frames, _running, _Task
from .uninterrupted import is_uninterrupted

# Prefixed, as the stdlib names the threads it creates: a thread dump shows whose it is
THREAD_NAME = "appinfra-rt-loop"


class LoopHost:
    """The runtime's event loop, on a thread of its own, shared by every async
    task. The thread starts with the first callback scheduled; once stop()
    begins, the host takes no new tasks."""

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
        """The running loop; RuntimeError before start() or after stop()."""
        if self._loop is None or self._thread is None or not self._thread.is_alive():
            raise RuntimeError("runtime loop is not running")
        return self._loop

    def on_loop_thread(self) -> bool:
        """True when called from the loop's own thread."""
        return self._thread is not None and threading.current_thread() is self._thread

    def _schedule(self, callback: Callable[[], object]) -> None:
        """Run *callback* on the loop soon, starting its thread if needed;
        RuntimeError once stop() has begun."""
        with self._lock:
            if self._closing:
                raise RuntimeError("runtime loop is stopping")
            if self._thread is None:
                self.start()
            self.loop.call_soon_threadsafe(callback)

    def start(self) -> None:
        """Start the loop on its own thread; once."""
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._serve, args=(self._loop,), name=THREAD_NAME, daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop the loop: cancel its tasks and wait up to *timeout* seconds for
        them; False if its thread still runs then.

        A later stop() waits again for a loop still ending. RuntimeError if
        called from the loop's own thread.
        """
        # Under the lock: _schedule() starts the thread under it, so a first
        # callback is either seen here, and its loop stopped, or refused
        with self._lock:
            if self._thread is None or self._loop is None:
                self._closing = True  # never started: none starts after
                return True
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
            return False
        self._thread = None
        self._loop = None
        return True

    def _serve(self, loop: asyncio.AbstractEventLoop) -> None:
        """Thread target: run *loop* until stop(), then end its tasks and close it."""
        asyncio.set_event_loop(loop)
        try:
            _resumed(loop.run_forever, lambda: self._after_exit(loop))
            tasks = asyncio.all_tasks(loop)
            calls.close(loop)  # first: a call's wait reads it, at any cancel
            for task in tasks:
                task.cancel(calls.CLOSING)  # ends a sync call's wait too
            gathered = asyncio.gather(*tasks, return_exceptions=True)
            # Ends once everything gathered has: resumed until then
            _resumed(lambda: loop.run_until_complete(gathered), lambda: None)
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()

    def _after_exit(self, loop: asyncio.AbstractEventLoop) -> None:
        """Stop *loop* again before its run resumes after an exit, if stop() began."""
        with self._lock:
            closing = self._closing
        if closing:
            loop.stop()


def _resumed(run: Callable[[], object], before_resume: Callable[[], None]) -> None:
    """Call *run*, a run of the loop, again after *before_resume*() each time a
    task's SystemExit or KeyboardInterrupt comes out of it."""
    while True:
        try:
            run()
            return
        except (SystemExit, KeyboardInterrupt):
            before_resume()


class _LoopTask(_Task):
    """Runs an async function as a task on a LoopHost's loop. Its cancel()
    raises CancelledError at the await it is parked on, once; an
    @uninterrupted function is not cancelled."""

    __slots__ = (
        "_host",
        "_aio",
        "_finished",
        "_waiters",
        "_stop_only",
        "_sync_lane",
        "_home",
        "_cancel_sent",
        "killed",
    )

    stop_signals = (asyncio.CancelledError, StoppedError)

    kind = TaskKind.LOOP
    claims_start = True

    def __init__(
        self,
        lg: Logger,
        on_end: Callable[[_Task], None],
        host: LoopHost,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
    ) -> None:
        """Initialize task on *host*'s loop; see _Task for the rest."""
        super().__init__(lg, on_end, task_id, name, fn, args, stop)
        self._host = host
        # Read here: the function is let go of as it is called
        self._stop_only = is_uninterrupted(fn)
        self._sync_lane = _on_sync_lane(fn)
        # A thread held for a @sync_lane task's sync calls while it runs
        self._home: calls.Home | None = None
        # Set on the loop by the one cancel the asyncio task gets (_cancel())
        self._cancel_sent = False
        self.killed = False  # set by hard_stop(), for was_killed()
        # Held here: the loop keeps only a weak reference to a task
        self._aio: asyncio.Task[None] | None = None
        self._finished = False
        # Events of join() calls waiting for the task to end; loop thread only
        self._waiters: list[threading.Event] | None = None

    def launch(self) -> None:
        """Schedule the task's creation on the loop; RuntimeError if it is stopping."""
        self._host._schedule(self._spawn)

    def _spawn(self) -> None:
        """On the loop: start the call's coroutine as the asyncio task, unless its
        stop is set already."""
        call = self._start_call()
        if call is None:  # its stop came first: it has ended
            self._joined()
            return
        try:
            fn, args = call
            if self._sync_lane:  # its sync calls on one thread, as a sync task's
                # Not self.id: a Scheduler's job makes its calls as its Task
                self._home = calls.hold(self.known_id(), self._context)
            coro = fn(*args)
        except BaseException as e:  # No coroutine, or no thread for its calls
            if self._home is not None:
                self._home.close()
                self._home = None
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

    def _send_cancel(self) -> None:
        """Have the loop cancel the asyncio task, once."""
        # RuntimeError: LoopHost.loop raises it while the loop's thread is
        # not alive. That is a host that stopped, whose shutdown ended the
        # task, and a forked child, where only the forking thread exists:
        # nothing is scheduled there, and nothing reaches the parent's loop
        with contextlib.suppress(RuntimeError):
            self._host.loop.call_soon_threadsafe(self._cancel)

    def _check_start(self) -> None:
        """Before the task's first step: cancel it if its stop is set."""
        if self.stop.is_set() and self._aio is not None:
            self._aio.cancel(calls.STOP)

    def _finish(self, aio: asyncio.Task[Any]) -> None:
        """On the loop: record the ended asyncio task's outcome and end the task."""
        self._aio = None
        if self._home is not None:  # its call thread is free for other calls
            self._home.close()
            self._home = None
        self._record(aio)
        self._ended_on_loop()

    def _record(self, aio: asyncio.Task[Any]) -> None:
        """Record the outcome of *aio*: a cancel it was asked for is a stop, a
        CancelledError the call raised on its own a failure."""
        if aio.cancelled():
            if aio.cancelling() and self.stop.is_set():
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

    def end_unlaunched(self, error: Exception) -> None:
        """_Task.end_unlaunched(): on any thread, as no asyncio task was made."""
        self._finished = True  # first: a join() from here on finds it so
        super().end_unlaunched(error)

    def _ended_on_loop(self) -> None:
        """On the loop: end the task and wake the join() calls waiting for it."""
        self._end()
        # Last, so the outcome is settled before is_running() reports the end
        self._joined()

    def _joined(self) -> None:
        """On the loop: the call is over; wake the join() calls waiting for it."""
        waiters, self._waiters = self._waiters, None
        self._finished = True
        for waiter in waiters or ():
            waiter.set()

    def cancel(self) -> None:
        """Set the task's stop, cancelling it on the loop unless @uninterrupted."""
        # First: a cancel before it is recorded as the function's own
        # CancelledError (_record())
        self.stop._mark()
        try:
            # Before the waits given the stop are woken: after, it would come
            # at an await of the cleanup that follows one
            if not self._stop_only:
                self._send_cancel()
        finally:  # whatever that raises: Ctrl-C
            self.stop.set()

    def _cancel(self) -> None:
        """On the loop: cancel the asyncio task, once, if it is still running."""
        if self._aio is not None and not self._cancel_sent:
            self._cancel_sent = True
            self._aio.cancel(calls.STOP)  # a call's wait tells it by it

    def hard_stop(self) -> None:
        """Set the task's stop and cancel the asyncio task, @uninterrupted or not."""
        self.killed = True
        self.stop._mark()  # in cancel()'s order
        try:
            with contextlib.suppress(RuntimeError):  # as in _send_cancel()
                self._host.loop.call_soon_threadsafe(self._interrupt)
        finally:  # whatever that raises: Ctrl-C
            self.stop.set()

    def _interrupt(self) -> None:
        """On the loop: cancel the asyncio task, if it is still running."""
        if self._aio is not None:
            self._cancel_sent = True
            self._aio.cancel(calls.STOP)

    def join(self, timeout: float | None = None) -> bool:
        """Block up to *timeout* seconds for the task to end; False if it has not."""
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
        """On the loop: forget *ended*, whose wait timed out."""
        if self._waiters is not None and ended in self._waiters:
            self._waiters.remove(ended)

    def is_running(self) -> bool:
        """True until the asyncio task has ended."""
        return not self._finished


def was_killed() -> bool:
    """True if the loop task the caller runs in was hard-stopped: the
    interruption it sees is a kill's, not a cancel's."""
    running = _running()
    task = None if running is None else running.task()
    return isinstance(task, _LoopTask) and task.killed
