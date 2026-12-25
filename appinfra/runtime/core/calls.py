# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""TaskContext.call(): a callable of either kind, called as part of the task
that awaits it; a sync one on a call thread, shared by the process, or on
the main thread of a process task's child, for the task its call runs as."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import os
import queue
import threading
import weakref
from collections.abc import Callable, Coroutine
from typing import Any

from .callables import _async_callable, _check_has_result
from .uninterrupted import is_uninterrupted

# The message of the cancels a closing loop ends its tasks with. Not what a
# wait reads: a cancel that comes while another is pending loses its message
CLOSING = "appinfra: the runtime's loop is closing"

# The message of the cancels the runtime stops a task with: a call's wait
# tells them from the task's own asyncio code's, asyncio.timeout()'s say
STOP = "appinfra: the runtime stops the task"

# The runtimes' loops that are closing: on one, a call's wait ends at the
# first cancel, leaving its function to a thread no one waits for
_closing: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def close(loop: asyncio.AbstractEventLoop) -> None:
    """Mark *loop* closing, before it cancels the tasks left on it."""
    _closing.add(loop)


def loop_closing() -> bool:
    """True on a runtime's event loop once it is closing: a task cancelled
    there is to call nothing it would wait for, as the loop's last wait has
    no bound."""
    try:
        return asyncio.get_running_loop() in _closing
    except RuntimeError:  # no loop running here
        return False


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
            if (next_work := self._next()) is None:
                return
            work = next_work

    def _next(self) -> Work | None:
        """The next work for this idle thread; None once it retires."""
        while True:
            try:
                return self._work.get(timeout=self._idle_for)
            except queue.Empty:
                with self._lock:
                    if self._work.empty():  # unclaimed: retire
                        self._idle -= 1
                        return None
                # Claimed as the wait ended, maybe for another idle thread to
                # take: this one is still counted idle, so it waits again


_threads = _Threads(_IDLE)


def _fresh_threads() -> None:
    """In a forked child, which has none of its parent's threads."""
    global _threads
    _threads = _Threads(_IDLE)


os.register_at_fork(after_in_child=_fresh_threads)


class Home:
    """A thread that serves the sync calls of one task while it is free: a
    process task child's main thread, for the task its async call runs as, or
    a call thread held for a @sync_lane task. A call that finds it busy runs
    on another call thread."""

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


# Set in a task's context: by a process task child as its async call's task
# is made, which copies it, or by hold(). Read by that task alone, as the
# tasks it spawns copy it too
_home: contextvars.ContextVar[Home | None] = contextvars.ContextVar(
    "appinfra_runtime_call_home", default=None
)


def hold(task_id: int, context: contextvars.Context) -> Home | None:
    """Hold a call thread for the sync calls of the task whose context is
    *context*, and whose this_task().id is *task_id*: the Home to close as the
    task ends. None if it has one already, a process task child's main thread."""
    home = context.run(_home.get)
    if home is not None and home.task_id == task_id:
        return None
    home = Home(task_id)
    context.run(_home.set, home)
    _threads.submit(functools.partial(_serving, home))
    return home


def _serving(home: Home) -> Callable[[], None]:
    """A call thread's work while held: serve *home* until it closes."""
    home.serve()
    return _nothing


def _nothing() -> None:
    """No outcome to hand over."""


def _submit(task_id: int, work: Work) -> None:
    """Run *work*, a call of task *task_id*, at its home if it is free, else
    on a call thread."""
    home = _home.get()
    # Its own task's alone: the tasks that task spawns copy the home too
    if home is None or home.task_id != task_id or not home.take(work):
        _threads.submit(work)


def call(
    task_id: int, fn: Callable[..., Any], args: tuple[Any, ...], uninterrupted: bool
) -> Coroutine[Any, Any, Any]:
    """TaskContext.call() for task *task_id*: what the task awaits for the call."""
    # No coroutine of the runtime's stays between the task and a call it
    # parks in, but the one a call run to its end needs
    if _async_callable(fn):
        _check_has_result(fn)
        if not (uninterrupted or is_uninterrupted(fn)):
            own: Coroutine[Any, Any, Any] = fn(*args)  # the call's own
            return own
        return _to_end(functools.partial(_begun, fn, args))
    return _to_end(functools.partial(_handed, task_id, fn, args))


def _begun(fn: Callable[..., Any], args: tuple[Any, ...]) -> asyncio.Future[Any]:
    """Begin async *fn*(*args*) as a task of its own; its outcome."""
    begun: asyncio.Future[Any] = asyncio.ensure_future(fn(*args))
    return begun


def _handed(
    task_id: int, fn: Callable[..., Any], args: tuple[Any, ...]
) -> asyncio.Future[Any]:
    """Hand plain *fn*(*args*), a call of task *task_id*, to a thread; its
    outcome."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[Any] = loop.create_future()
    # A copy per call: a context runs on one thread at a time
    context = contextvars.copy_context()
    _submit(task_id, functools.partial(_run, loop, done, context, fn, args))
    return done


def _wake(waiter: asyncio.Future[None], _done: asyncio.Future[Any]) -> None:
    """End a wait for a call's outcome, unless a cancel has."""
    if not waiter.done():
        waiter.set_result(None)


async def _to_end(begin: Callable[[], asyncio.Future[Any]]) -> Any:
    """Begin a call and wait for its outcome through every cancel of the
    awaiting task. A runtime stop's cancel alone is asked for again, for the
    next await, and the outcome returned; any other is raised here once the
    call has ended."""
    task = asyncio.current_task()
    assert task is not None, "awaited in a task"
    done = begin()
    # Seen as it lands, not by the cancelling count: a cancel asked for
    # before the call, and delivered in it, leaves the count as it was
    cancelled = ordinary = False
    while not done.done():
        # A future of this wait's own: a cancel of this task ends the wait
        # alone, and neither *done*'s error nor its cancel is raised here
        waiter: asyncio.Future[None] = task.get_loop().create_future()
        done.add_done_callback(functools.partial(_wake, waiter))
        try:
            await waiter
        except asyncio.CancelledError as e:
            if task.get_loop() in _closing:
                done.add_done_callback(_read)  # it ends with no one waiting
                raise
            cancelled = True
            # Told by its message: an @uninterrupted task's stop sends none.
            # Of two cancels before the task wakes, asyncio keeps the first
            # one's message: a stop's first, the other is taken for it
            ordinary = ordinary or e.args != (STOP,)
    return _ended(task, done, cancelled, ordinary)


def _ended(
    task: asyncio.Task[Any], done: asyncio.Future[Any], cancelled: bool, ordinary: bool
) -> Any:
    """The outcome of an ended call, or the cancel that came in it."""
    if ordinary:
        _read(done)
        # Its asyncio code's own, asyncio.timeout()'s say: raised as it would
        # have been at the wait, so the scope that asked for it can tell it,
        # a stop's that came too still counted
        raise asyncio.CancelledError
    if cancelled:
        # The runtime's stop: the outcome is the step's, the cancel asked for
        # again with its count kept, for the next await
        task.uncancel()
        task.cancel()
    return done.result()


def _read(done: asyncio.Future[Any]) -> None:
    """Read the ended call's dropped outcome: asyncio reports an error never
    read."""
    if not done.cancelled():
        done.exception()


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
