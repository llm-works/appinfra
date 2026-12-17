# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""TaskContext.call(): a callable of either kind, called as part of the task
that awaits it; a sync one on a thread of the runtime's own, or on the main
thread of a process task's child, for the task its call runs as."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import os
import queue
import threading
from collections.abc import Callable
from typing import Any

from .callables import _async_callable, _check_has_result

# Seconds a thread waits for another call before it retires
_IDLE = 30.0
_THREAD_NAME = "appinfra-rt-call"

# A call's work: runs the call, and returns what hands its outcome over, run
# once the thread is idle again
Work = Callable[[], Callable[[], None]]


class _Threads:
    """Daemon threads that run calls, kept while idle for a while. None is
    joined at exit, and none is ever taken back: a call that never returns
    keeps its thread."""

    def __init__(self, idle: float) -> None:
        self._idle_for = idle
        self._lock = threading.Lock()  # guards _idle, and puts on _work
        self._idle = 0  # threads waiting for work, none claimed yet
        self._work: queue.SimpleQueue[Work] = queue.SimpleQueue()

    def submit(self, work: Work) -> None:
        """Run *work* on an idle thread, or on a new one if none is."""
        with self._lock:
            if self._idle:
                self._idle -= 1  # claimed: the thread takes what is put
                self._work.put(work)
                return
        thread = threading.Thread(
            target=self._serve, args=(work,), name=_THREAD_NAME, daemon=True
        )
        thread.start()

    def _serve(self, work: Work) -> None:
        """Run *work*, then what comes, until idle for too long."""
        while True:
            hand_over = work()
            # Idle before the outcome is handed over: a call its caller makes
            # next finds this thread
            with self._lock:
                self._idle += 1
            hand_over()
            try:
                work = self._work.get(timeout=self._idle_for)
            except queue.Empty:
                with self._lock:
                    if self._work.empty():  # unclaimed: retire
                        self._idle -= 1
                        return
                # Claimed as the wait ended: its work was put under the lock
                work = self._work.get_nowait()


_threads = _Threads(_IDLE)


def _fresh_threads() -> None:
    """In a forked child, which has none of its parent's threads."""
    global _threads
    _threads = _Threads(_IDLE)


os.register_at_fork(after_in_child=_fresh_threads)


class Home:
    """A thread that serves the sync calls of one task while it is free: a
    process task child's main thread, for the task its async call runs as. A
    call that finds it busy runs on a thread of the runtime's."""

    def __init__(self, task_id: int) -> None:
        self.task_id = task_id
        self._lock = threading.Lock()  # guards _free and _closed
        self._free = True
        self._closed = False
        self._work: queue.SimpleQueue[Work | None] = queue.SimpleQueue()

    def take(self, work: Work) -> bool:
        """Run *work* here; False if busy or closed."""
        with self._lock:
            if not self._free or self._closed:
                return False
            self._free = False
            self._work.put(work)
            return True

    def serve(self) -> None:
        """On the home thread: run the work taken, until closed."""
        while (work := self._work.get()) is not None:
            hand_over = work()
            # Free before the outcome is handed over: the call its task makes
            # next finds this thread
            with self._lock:
                self._free = True
            hand_over()

    def close(self) -> None:
        """Take no more work; serve() returns once the work taken is done."""
        with self._lock:
            self._closed = True
        self._work.put(None)


# Set in a process task child's context as its async call's task is made,
# which copies it; read by that task alone, as the tasks it spawns copy it too
_home: contextvars.ContextVar[Home | None] = contextvars.ContextVar(
    "appinfra_runtime_call_home", default=None
)


def _submit(task_id: int, work: Work) -> None:
    """Run *work*, a call of task *task_id*, at its home if it is free, else
    on a thread of the runtime's."""
    home = _home.get()
    # Its own task's alone: the tasks that task spawns copy the home too
    if home is None or home.task_id != task_id or not home.take(work):
        _threads.submit(work)


async def call(
    task_id: int, fn: Callable[..., Any], args: tuple[Any, ...], uninterrupted: bool
) -> Any:
    """TaskContext.call() for task *task_id*, on the awaiting task's loop."""
    if _async_callable(fn):
        _check_has_result(fn)
        if not uninterrupted:
            return await fn(*args)
        return await _to_end(asyncio.ensure_future(fn(*args)))
    loop = asyncio.get_running_loop()
    done: asyncio.Future[Any] = loop.create_future()
    # A copy per call: a context runs on one thread at a time
    context = contextvars.copy_context()
    _submit(task_id, functools.partial(_run, loop, done, context, fn, args))
    return await _to_end(done)


async def _to_end(done: asyncio.Future[Any]) -> Any:
    """Wait for *done* through every cancel of the awaiting task, and return
    its outcome; a cancel that came is asked for again, for the next await."""
    task = asyncio.current_task()
    assert task is not None, "awaited in a task"
    # Seen as it lands, not by the cancelling count: a cancel asked for
    # before the call, and delivered in it, leaves the count as it was
    cancelled = False
    while not done.done():
        # Unlike a shield, wait() raises neither *done*'s error nor a cancel
        # into it: a cancel of this task ends the wait alone
        try:
            await asyncio.wait((done,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        # Asked again, its count kept: asyncio.timeout() and TaskGroup tell
        # their own cancels from others' by it
        task.uncancel()
        task.cancel()
    return done.result()


def _run(
    loop: asyncio.AbstractEventLoop,
    done: asyncio.Future[Any],
    context: contextvars.Context,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
) -> Callable[[], None]:
    """On a call thread: call *fn* in *context*; returns what settles *done*
    on *loop* with the outcome."""
    try:
        settle = functools.partial(_set_result, done, context.run(fn, *args))
    except StopIteration as e:  # a Future refuses it
        error = RuntimeError("the call raised StopIteration")
        error.__cause__ = e
        settle = functools.partial(_set_exception, done, error)
    except BaseException as e:
        settle = functools.partial(_set_exception, done, e)
    return functools.partial(_hand_over, loop, settle)


def _hand_over(loop: asyncio.AbstractEventLoop, settle: Callable[[], None]) -> None:
    """Run *settle* on *loop*; dropped once the loop has closed, with no one
    waiting for the outcome."""
    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(settle)


def _set_result(done: asyncio.Future[Any], result: Any) -> None:
    if not done.done():
        done.set_result(result)


def _set_exception(done: asyncio.Future[Any], error: BaseException) -> None:
    if not done.done():
        done.set_exception(error)
