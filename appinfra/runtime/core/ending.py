# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A runtime's tasks' ends: the waits for them, what is called at them, and
their report."""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from collections.abc import Callable
from typing import Any

from ...log import Logger
from ...stop import StopLike
from ..chan.waiter import Outcome, ThreadWaiter, check_off_io, park
from ..errors import StoppedError, TaskLostError
from ..until import _until
from .delivery import Delivery
from .ends import _done, _late, _noop, _outcome
from .task import TaskDone, _in_task, _Task


class _Wake:
    """The wake of a wait for a task's end: called after the task is marked
    ended, where an end hook is called before."""

    __slots__ = ("_fn",)

    def __init__(self, fn: Callable[[], None]) -> None:
        """The wake calling *fn*."""
        self._fn = fn

    def __call__(self) -> None:
        """Wake the wait."""
        self._fn()


class Ending:
    """How a runtime's tasks end: on_end() reports one whose call has ended,
    lose() one lost; the rest wait for an end or register for it."""

    def __init__(
        self,
        lg: Logger,
        lock: threading.Lock,
        delivery: Delivery,
        drop: Callable[[_Task], bool],
    ) -> None:
        """*lock* is the runtime's, which guards each task's end state too;
        *drop* takes a task out of the runtime's table, with it held, and
        returns whether it was still there."""
        self._lg = lg
        self._lock = lock
        self._delivery = delivery
        self._drop = drop

    # -- a task's waits: Task.wait(), await task, Task.detach() --------------

    def wait(self, t: _Task, timeout: float | None) -> Any:
        """Task.wait(): block until *t* has ended, then its outcome."""
        if not self.block(t, self._check_wait(t, outcome=True), timeout, None):
            raise TimeoutError(f"task {t.id} is still running")
        return _outcome(t)

    def join(self, t: _Task, timeout: float | None, stop: StopLike | None) -> bool:
        """Task.join(): block until *t* has ended; False if it runs past *timeout*."""
        return self.block(t, self._check_wait(t, outcome=False), timeout, stop)

    def _check_wait(self, t: _Task, *, outcome: bool) -> bool:
        """Whether *t* has ended, for a wait about to begin; RuntimeError for a
        wait in *t*'s own context, or for the *outcome* of a detached task or
        of one whose outcome this process is not told."""
        if _in_task(t):
            raise RuntimeError(f"task {t.id} cannot wait for itself")
        if outcome and not t.tells_outcome:
            raise RuntimeError(f"task {t.id}'s outcome is not told in this process")
        with self._lock:
            if outcome and t.detached:
                raise RuntimeError(f"task {t.id} is detached")
            # Its outcome is settled once the end is recorded, though its
            # thread may not have run its last line yet: no wait for it then
            return t.ended

    def block(
        self, t: _Task, ended: bool, timeout: float | None, stop: StopLike | None
    ) -> bool:
        """Block up to *timeout* seconds until *t* has ended, unless it has
        *ended* already; False if it is still running then, StoppedError if
        *stop* is set first."""
        if ended:
            return True
        if timeout == 0:
            return False  # Nothing to wait for: allowed on the loop as well
        # On any loop, as Chan and Pool.spawn() refuse: the runtime's own or a
        # caller's. An ended task can still be collected
        if asyncio._get_running_loop() is not None:
            raise RuntimeError(
                f"waiting for task {t.id} would block the event loop; "
                "await task, or await task.ajoin()"
            )
        check_off_io(f"waiting for task {t.id}")
        # Not the join of its thread, loop task or child, which a task lost
        # meanwhile would outlast
        waiter, left = ThreadWaiter(), list[Outcome]()
        forget = self.wake_when_ended(t, waiter.wake)
        try:
            park(waiter, left.append, timeout, stop)
        finally:
            forget()
        # Set once, never cleared: read without the lock, after the wait
        if t.ended:
            return True
        if Outcome.STOPPED in left:
            raise StoppedError("stopped while waiting")
        return False

    async def await_(self, t: _Task) -> Any:
        """``await task``: as wait(), on the caller's loop."""
        self._check_wait(t, outcome=True)
        await self._until_ended(t, None)
        return _outcome(t)

    async def ajoin(self, t: _Task, timeout: float | None) -> bool:
        """``await task.ajoin()``: as join(), on the caller's loop."""
        self._check_wait(t, outcome=False)
        return await self._until_ended(t, timeout)

    async def _until_ended(self, t: _Task, timeout: float | None) -> bool:
        """Await until *t* has ended; False if *timeout* seconds pass first."""
        # t.ended is read without the lock: set once, under it, and never
        # cleared. One that ends right after the first read is caught by
        # wake_when_ended(), which wakes at once
        return await _until(
            functools.partial(self.wake_when_ended, t), lambda: t.ended, timeout
        )

    def wake_when_ended(self, t: _Task, wake: Callable[[], None]) -> Callable[[], None]:
        """Call *wake* once *t* is marked ended; returns what unregisters it."""
        return self.at_end(t, _Wake(wake))

    def when_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Task._when_ended(): call *fn* as *t* ends, before it is marked ended."""
        return self.at_end(t, fn)

    def when_returned(self, t: _Task, fn: Callable[[], None]) -> None:
        """Task._when_returned(): call *fn* once *t*'s call itself has ended."""
        with self._lock:
            if not t.returned:
                if t.on_returned is None:
                    t.on_returned = []
                t.on_returned.append(fn)
                return
            if not t.lost and not t.ended:  # as on_end() queues them
                t.wakes = [*(t.wakes or ()), fn]
                return
        fn()

    def tell_end(self, t: _Task, fn: Callable[[TaskDone], None]) -> Callable[[], None]:
        """Task._on_end(): call *fn* with *t*'s end once it is marked ended."""

        def tell() -> None:
            # What a hook raises is kept from the wakes and the TaskDone that
            # follow it. An interrupt on the main thread, where _on_end() on an
            # ended task or what lost the task tells it, is the user's Ctrl-C:
            # raised, not logged
            try:
                fn(_done(t))
            except Exception as e:
                self._log_end_hook(t, e)
            except BaseException as e:
                if threading.current_thread() is threading.main_thread():
                    raise
                self._log_end_hook(t, e)

        return self.at_end(t, _Wake(tell))

    def at_end(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Register *fn* for *t*'s end, calling it now if *t* has ended; returns
        what unregisters it."""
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

    def detach(self, t: _Task) -> None:
        """Task.detach(): nobody waits for *t*; its failure is logged, unless
        it has a done channel: its end goes there, and nowhere once that
        channel is closed."""
        with self._lock:
            if t.detached:
                return
            t.detached = True
            ended = t.ended
        if ended and t.done_chan is None and t.done_by != "main":
            self._log_failure(t)

    # -- a task's end -------------------------------------------------------

    def on_end(self, t: _Task) -> None:
        """Once *t*'s call has ended: report its end. One lost before ended
        then: its done channel alone hears how the call ended after all."""
        with self._lock:
            self._drop(t)
            self._delivery.begin(t)
            lost, t.returned = t.lost, True
            # Latest first: a pool has its slot back before one in front of it,
            # which registered first, passes its own on
            on_returned, t.on_returned = (t.on_returned or [])[::-1], None
            if not lost and on_returned:
                # As end hooks, after those registered: what a freed slot lets
                # run finds what they recorded. Before the end is seen
                t.wakes = [*(t.wakes or ()), *on_returned]
        try:
            if not lost:
                self._report_end(t)
                return
            for fn in on_returned:
                self._call_end_hook(t, fn)
            self._send_late(t)
        finally:
            self._delivery.finish(t)

    def lose(self, t: _Task, *, warn: bool) -> None:
        """Declare *t*, still running after its hard stop, lost: it has ended
        for the runtime, with a TaskLostError, and its call is left running,
        logged if *warn*. Not one that ended meanwhile, or is lost already."""
        with self._lock:
            if not self._drop(t):
                return
            # Before ended, and never cleared: Task.state reads it so, unlocked
            t.lost, t.lost_at = True, time.monotonic()
            t.ended_cancelled = True  # its hard stop, if nothing marked it
            self._delivery.begin(t)
        try:
            # Before the end is reported: a wait it wakes finds this settled,
            # and neither a late end nor a late placement changes it
            t.never_accepted(TaskLostError(t.id))
            if warn:
                extra = {"task_id": t.id, "task_name": t.name}
                self._lg.warning("task lost", extra=extra)
            self._report_loss(t)
        finally:
            self._delivery.finish(t)

    def _report_loss(self, t: _Task) -> None:
        """Report the end of *t*, lost."""
        try:
            self._report_end(t)
        finally:  # whatever it raises: an end function's Ctrl-C
            self._send_late(t)  # if its call has ended meanwhile

    def _send_late(self, t: _Task) -> None:
        """Send how the call of *t*, lost, ended after all: at the second call,
        of one as its loss has been reported and one as its call has ended."""
        with self._lock:
            due, t.late_due = t.late_due, True
        if not due:
            return
        self._delivery.send(t, _late(t))
        t.result = t.exception = t.exception_tb = None  # the task keeps neither

    def _report_end(self, t: _Task) -> None:
        """*t* has ended, or is lost: run its end hooks, mark it ended, wake its
        waits, and send its TaskDone on its done channel or, if it is detached,
        log its failure. An interrupt a wake raised, on the main thread, is
        raised after all that."""
        wakes, detached = self._end_after_hooks(t)
        interrupt: BaseException | None = None
        for wake in wakes:
            try:
                wake()
            except Exception as e:
                self._log_end_hook(t, e)
            except BaseException as e:
                interrupt = interrupt or e
        if t.done_chan is not None:
            self._delivery.send(t, _done(t))
        elif detached and t.done_by != "main":
            self._log_failure(t)
        if interrupt is not None:
            raise interrupt

    def _end_after_hooks(self, t: _Task) -> tuple[list[_Wake], bool]:
        """Call *t*'s hooks, then mark it ended; returns the wakes of its waits
        and whether it is detached."""
        wakes: list[_Wake] = []
        while True:
            with self._lock:
                entries, t.wakes = t.wakes, None
                if not entries:
                    # With ended, under the lock a cancel marks the task with:
                    # one made while it was alive counts, one after does not
                    t.ended_cancelled = t.cancelled_so_far()
                    # Last: lost and the outcome are set before, as Task.state
                    # reads them, unlocked
                    t.ended = True
                    return wakes, t.detached
            for entry in entries:
                if isinstance(entry, _Wake):
                    wakes.append(entry)
                else:
                    self._call_end_hook(t, entry)

    def _call_end_hook(self, t: _Task, fn: Callable[[], None]) -> None:
        """Call *fn*, registered for *t*'s end; an exception is logged."""
        try:
            fn()
        except Exception as e:
            self._log_end_hook(t, e)

    def _log_end_hook(self, t: _Task, error: BaseException) -> None:
        """Log *error*, raised by a function registered for *t*'s end."""
        self._lg.warning(
            "task end hook failed",
            extra={"task_id": t.id, "task_name": t.name, "exception": error},
        )

    def _log_failure(self, t: _Task) -> None:
        """Log the failure of a task nobody waits for."""
        if t.exception is not None:
            self._lg.warning(
                "task failed",
                extra={"task_id": t.id, "task_name": t.name, "exception": t.exception},
            )
