# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every runtime is, the root's (Runtime) and a process task's child's
(_InChildRuntime): it spawns tasks on its event loop or on threads of their
own, reports their ends, and stops them."""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from collections.abc import Callable
from typing import Any

from ...log import Logger, LoggerFactory
from .. import fork
from ..chan import Chan, ClosedError
from ..chan.proxy import _ChanProxy
from ..chan.waiter import Outcome, StopLike, ThreadWaiter, check_off_io, park
from ..config import Config
from ..errors import NotRunningError, StoppedError, TaskLostError
from ..io import IO
from ..relay import ThreadRelay
from ..stop import StopSignal
from ..until import _until
from ..waits import _waiting
from .args import (
    _check_has_result,
    _lg_suffix,
    _makes_coroutine,
    _task_name,
    _task_target,
)
from .ends import _asend, _done, _late, _noop, _outcome, _snapshot
from .gate import run_gates, take_gates
from .ids import TaskIds
from .loop import LoopHost, _LoopTask
from .shutdown import IO_STOP_FLOOR, _unjoined
from .task import Spawner, Target, Task, TaskDone, TaskKind, _in_task, _Task
from .thread import _ThreadTask

# Seconds shutdown() waits at least for the ends still being sent, once its
# budget is spent: one that crosses to another process arrives well within it
SEND_FLOOR = 0.1


def _check_may_wait(call: str) -> None:
    """Refuse Runtime.*call*(), which blocks, in a coroutine on any event loop
    and on a runtime's I/O thread."""
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            f"Runtime.{call}() would block the event loop; await a{call}()"
        )
    check_off_io(f"Runtime.{call}()")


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


class _Runtime:
    """A runtime, as the root's and a child's share it; they differ in the
    overrides: _task_for(), _on_close() and _stop_io()."""

    def __init__(self, lg: Logger, config: Config) -> None:
        """A runtime not yet running, configured by *config*."""
        self._lg = lg
        self._config = config
        self._host = LoopHost()
        # The process's rt-io for this runtime's links: the root's makes and
        # stops it, a child's is the child's
        self._io: IO | None = None
        # Where the records the children log are handled; its thread, if it
        # has one, starts with the first record. Closed after rt-io
        self._relay = ThreadRelay(lg)
        # Set as shutdown() begins; in a process task's child, that task's
        # stop: a task spawned once it is set starts stopped
        self._root = StopSignal()
        self._lock = threading.Lock()  # guards everything below
        # The tasks still running, for shutdown(); a task keeps its own outcome
        self._tasks: dict[int, _Task] = {}
        # Those of them not yet launched: each waits for a gate (gate.py)
        self._pending: dict[int, _Task] = {}
        # The root's block; a child's runtime is given its own
        self._ids = TaskIds(0)
        self._started_runtime = self._closing = False
        # What shutdown() waits for: the thread of each end report under way
        # that sends a TaskDone, and how many of those the loop has yet to send
        self._reporting: list[int] = []
        self._unsent = 0
        self._reported = threading.Condition(self._lock)  # one of them is done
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
        """The runtime's logger, which its tasks log through or derive from."""
        return self._lg

    # -- spawn --------------------------------------------------------------

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        target: Target | None = None,
        derive_lg: str | None = None,
    ) -> Task:
        """Call *fn*(*args*) as a task, where *target* says.

        Args:
            done: A channel the task's TaskDone is sent on; detaches the task.
            target: LOCAL calls *fn* on the loop if async, else on a thread.
                SCHED leaves the place to the runtime's spawner, or in a
                Scheduler's worker to that Scheduler. ISOLATED calls *fn* in a child
                process: arguments and outcome are pickled. None is the
                runtime config's default_target.
            derive_lg: Suffix of a logger of the task's own, as this_task().lg.

        Raises:
            NotRunningError: If the runtime is not running; a RuntimeError.
            RuntimeError: In a process forked while a runtime ran.
            TypeError: If *fn* is the spawner's to place and does not pickle.
            ValueError: For SCHED with no Scheduler to place it: the runtime
                has no spawner, and this is not a Scheduler's worker.
        """
        return self._spawn_for(self, fn, args, name, done, target, derive_lg)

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
    ) -> Task:
        """spawn(), for a task whose this_task() spawns through *spawner*.
        *task_id* is its id if not None: one no other task has."""
        name = _task_name(name)
        derive_lg = _lg_suffix(derive_lg)
        target = _task_target(target, Target.LOCAL)
        _check_has_result(fn)

        def make(_: Callable[[_Task], None], task_id: int, stop: StopSignal) -> _Task:
            # e.g. derive_lg's name held by a library's logger: raises
            call = (task_id, name, fn, args, stop, target, derive_lg)
            return self._task_for(*call, spawner)

        return self._admit(make, task_id, done, spawner)

    def _admit(
        self,
        make: Callable[[Callable[[_Task], None], int, StopSignal], _Task],
        task_id: int | None,
        done: Chan[TaskDone] | None,
        spawner: Spawner,
    ) -> Task:
        """Take the task *make*(on_end, id, stop) makes among the runtime's,
        bound to *spawner*, and launch it, once it has passed the gates of the
        spawn under way; its id is *task_id* if not None. *on_end* is what the
        task reports its end to."""
        fork.check()
        gates = take_gates()  # before the task is made: it does not inherit them
        stop = StopSignal()
        with self._lock:
            if not self._started_runtime or self._closing:
                raise NotRunningError("runtime is not running")
            assert self._io is not None  # set as the runtime starts
            if task_id is None:
                task_id = self._ids.take()
            t = make(self._end_hook, task_id, stop)
            t.bind(spawner, self._io.call_soon)
            # Under the lock: once the runtime's stop is set, what cancels its
            # tasks finds this one, or it starts stopped
            if self._root.is_set():
                stop.set()
            t.done_chan = done
            t.detached = done is not None
            self._tasks[task_id] = t
            # Under the lock, so shutdown() never finds a task here neither
            # launched nor pending
            if gates:
                self._keep_pending(t)
            else:
                self._launch(t)
        task = Task._of(self, t)
        if gates:
            run_gates(gates, task, functools.partial(self._launch_pending, t))
        return task

    def _task_for(
        self,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
        target: Target,
        derive_lg: str | None,
        spawner: Spawner,
    ) -> _Task:
        """The task for *fn*: on the loop if it makes a coroutine, else on a
        thread. *spawner* is what its this_task() spawns through."""
        assert target is not Target.ISOLATED, "made by a subclass"
        lg = (
            self._lg if derive_lg is None else LoggerFactory.derive(self._lg, derive_lg)
        )
        if _makes_coroutine(fn):
            return _LoopTask(
                lg, self._end_hook, self._host, task_id, name, fn, args, stop
            )
        return _ThreadTask(lg, self._end_hook, task_id, name, fn, args, stop)

    def _launch(self, t: _Task) -> None:
        """Launch *t*, under the lock; one that fails to launch leaves the runtime."""
        try:
            t.launch()
        except BaseException:
            del self._tasks[t.id]
            t.stop.set()
            raise

    def _keep_pending(self, t: _Task) -> None:
        """Keep *t* pending, under the lock: placed once it is launched."""
        self._pending[t.id] = t
        if t.accepted_at_spawn:
            t.acceptance = None

    def _launch_pending(self, t: _Task) -> bool:
        """Launch *t* if it is pending, or discard it if its stop is set;
        False if it is not pending. One that fails to launch ends with its
        error. Never raises: a gate calls it."""
        with self._lock:
            if self._pending.pop(t.id, None) is not t:
                return False
            error: Exception | None = None
            if not t.stop.is_set():
                if t.accepted_at_spawn:  # placed now
                    t.accept()
                try:
                    self._launch(t)
                    return True
                except Exception as e:
                    error = e
        # Not under the lock: the end is reported here
        if error is None:
            self._discard(t)
        elif t._never_called():  # else a kill ended it meanwhile
            t._raised(error)
            t._end()
        return True

    def _discard(self, t: _Task) -> None:
        """End *t*, never launched, its stop set, without its call."""
        try:
            t.discard()
        except Exception as e:  # as a loop that has stopped refuses it
            if not t._never_called():  # a kill ended it meanwhile
                return
            self._lg.warning(
                "discard of a pending task failed",
                extra={"task_id": t.id, "exception": e},
            )
            t.stopped = True
            t._end()

    def _end_pending(self, tasks: list[_Task]) -> list[_Task]:
        """Discard those of *tasks* still pending, each with its stop set:
        each ends without its call; returns them."""
        ended = []
        for t in tasks:
            if t.id in self._pending:  # read unlocked: _launch_pending() decides
                t.stop.set()
                if self._launch_pending(t):
                    ended.append(t)
        return ended

    # -- a task's waits: Task.wait(), await task, Task.detach() --------------

    def _wait(self, t: _Task, timeout: float | None) -> Any:
        """Task.wait(): block until *t* has ended, then its outcome."""
        if not self._block(t, self._check_wait(t, outcome=True), timeout, None):
            raise TimeoutError(f"task {t.id} is still running")
        return _outcome(t)

    def _join(self, t: _Task, timeout: float | None, stop: StopLike | None) -> bool:
        """Task.join(): block until *t* has ended; False if it runs past *timeout*."""
        return self._block(t, self._check_wait(t, outcome=False), timeout, stop)

    def _check_wait(self, t: _Task, *, outcome: bool) -> bool:
        """Whether *t* has ended, for a wait about to begin; RuntimeError for a
        wait in *t*'s own context, or for the *outcome* of a detached task."""
        if _in_task(t):
            raise RuntimeError(f"task {t.id} cannot wait for itself")
        with self._lock:
            if outcome and t.detached:
                raise RuntimeError(f"task {t.id} is detached")
            # Its outcome is settled once the end is recorded, though its
            # thread may not have run its last line yet: no wait for it then
            return t.ended

    def _block(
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
        forget = self._wake_when_ended(t, waiter.wake)
        try:
            with _waiting():  # told of at once: park() tells of one that lasts
                park(waiter, left.append, timeout, stop)
        finally:
            forget()
        # Set once, never cleared: read without the lock, after the wait
        if t.ended:
            return True
        if Outcome.STOPPED in left:
            raise StoppedError("stopped while waiting")
        return False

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
        """Await until *t* has ended; False if *timeout* seconds pass first."""
        # t.ended is read without the lock: set once, under it, and never
        # cleared. One that ends right after the first read is caught by
        # _wake_when_ended(), which wakes at once
        return await _until(
            functools.partial(self._wake_when_ended, t), lambda: t.ended, timeout
        )

    def _wake_when_ended(
        self, t: _Task, wake: Callable[[], None]
    ) -> Callable[[], None]:
        """Call *wake* once *t* is marked ended; returns what unregisters it."""
        return self._at_end(t, _Wake(wake))

    def _when_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Task._when_ended(): call *fn* as *t* ends, before it is marked ended."""
        return self._at_end(t, fn)

    def _when_returned(self, t: _Task, fn: Callable[[], None]) -> None:
        """Task._when_returned(): call *fn* once *t*'s call itself has ended."""
        with self._lock:
            if not t.returned:
                if t.on_returned is None:
                    t.on_returned = []
                t.on_returned.append(fn)
                return
            if not t.lost and not t.ended:  # as _on_end() queues them
                t.wakes = [*(t.wakes or ()), fn]
                return
        fn()

    def _tell_end(self, t: _Task, fn: Callable[[TaskDone], None]) -> Callable[[], None]:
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

        return self._at_end(t, _Wake(tell))

    def _at_end(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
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

    def _detach(self, t: _Task) -> None:
        """Task.detach(): nobody waits for *t*; its failure is logged."""
        with self._lock:
            if t.detached:
                return
            t.detached = True
            ended = t.ended
        if ended:
            self._log_failure(t)

    # -- a task's end -------------------------------------------------------

    def _on_end(self, t: _Task) -> None:
        """Once *t*'s call has ended: report its end. One lost before ended
        then: its done channel alone hears how the call ended after all."""
        with self._lock:
            self._tasks.pop(t.id, None)
            self._begin_report(t)
            lost, t.returned = t.lost, True
            on_returned, t.on_returned = t.on_returned or [], None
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
            self._finish_report(t)

    def _begin_report(self, t: _Task) -> None:
        """This thread reports an end of *t*, which shutdown() waits for if it
        sends a TaskDone; under the lock, as *t* leaves the runtime."""
        if t.done_chan is not None:
            self._reporting.append(threading.get_ident())

    def _finish_report(self, t: _Task) -> None:
        """This thread has reported the end of *t*: its TaskDone, if it sends
        one, is sent or left to the loop."""
        if t.done_chan is not None:
            with self._reported:
                self._reporting.remove(threading.get_ident())
                self._reported.notify_all()

    def _send_late(self, t: _Task) -> None:
        """Send how the call of *t*, lost, ended after all: at the second call,
        of one as its loss has been reported and one as its call has ended."""
        with self._lock:
            due, t.late_due = t.late_due, True
        if not due:
            return
        self._send_done(t, _late(t))
        t.result = t.exception = t.exception_tb = None  # the task keeps neither

    def _report_end(self, t: _Task) -> None:
        """*t* has ended, or is lost: run its end hooks, mark it ended, wake its
        waits and, if it is detached, send its TaskDone or log its failure. An
        interrupt a wake raised, on the main thread, is raised after all that."""
        wakes, detached = self._end_after_hooks(t)
        interrupt: BaseException | None = None
        for wake in wakes:
            try:
                wake()
            except Exception as e:
                self._log_end_hook(t, e)
            except BaseException as e:
                interrupt = interrupt or e
        if detached and t.done_chan is None:
            self._log_failure(t)
        elif detached:
            self._send_done(t, _done(t))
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

    def _send_done(self, t: _Task, end: TaskDone) -> None:
        """Send *end* on *t*'s done channel, if it has one, without waiting: a
        full one gets it from the loop, as it does any end after that one."""
        chan = t.done_chan
        if chan is None:
            return
        if isinstance(chan, _ChanProxy):
            self._send_on_loop(chan, _snapshot(end))
            return
        if not t.done_on_loop:
            try:
                chan.send(end, timeout=0)
                return
            except ClosedError:
                return  # nobody receives any more
            except TimeoutError:
                t.done_on_loop = True
        self._send_on_loop(chan, end)

    def _send_on_loop(self, chan: Chan[TaskDone], end: TaskDone) -> None:
        """Send *end* from the loop, once *chan* has room; dropped, and logged,
        if the loop is stopping."""
        # Through the host's gate: once it is stopping, the send would start
        # after the loop took the tasks to cancel, and outlive the loop
        send = functools.partial(self._send_later, chan, end)
        with self._lock:
            self._unsent += 1
        try:
            self._host._schedule(send)
        except RuntimeError as e:
            self._no_longer_unsent()
            self._lg.warning(
                "task end not delivered",
                extra={"task_id": end.task_id, "task_name": end.name, "exception": e},
            )

    def _send_later(self, chan: Chan[Any], value: Any) -> None:
        """On the loop: await room for *value* in an asyncio task of its own."""
        sending = asyncio.get_running_loop().create_task(_asend(chan, value))
        self._sending.add(sending)
        sending.add_done_callback(self._sent)

    def _sent(self, sending: asyncio.Task[None]) -> None:
        """On the loop: *sending* has ended."""
        self._sending.discard(sending)
        self._no_longer_unsent()

    def _no_longer_unsent(self) -> None:
        """The loop has sent one of the ends left to it, or will not."""
        with self._reported:
            self._unsent -= 1
            self._reported.notify_all()

    def _drain_sends(self, deadline: float) -> None:
        """Wait until *deadline*, and SEND_FLOOR seconds at least, until no end
        is being reported or left to the loop, whose stop cancels those left to
        it, logged here."""
        me = threading.get_ident()

        def drained() -> bool:
            # This thread's own report, if an end function called shutdown(),
            # cannot finish meanwhile
            return not self._unsent and all(ident == me for ident in self._reporting)

        with self._reported:
            self._reported.wait_for(
                drained, max(SEND_FLOOR, deadline - time.monotonic())
            )
            left = self._unsent
        if left:
            self._lg.warning("task ends not delivered", extra={"count": left})

    def _log_failure(self, t: _Task) -> None:
        """Log the failure of a task nobody waits for."""
        if t.exception is not None:
            self._lg.warning(
                "task failed",
                extra={"task_id": t.id, "task_name": t.name, "exception": t.exception},
            )

    # -- flush --------------------------------------------------------------

    def flush(self, timeout: float | None = None) -> None:
        """Wait for the tasks told to stop, then hard-stop those still running.

        Waits up to *timeout* seconds, the config's stop_timeout if None. Tasks
        not told to stop are left alone.

        One a hard stop did not end is lost: see Task.lost.

        Raises:
            RuntimeError: If called in a coroutine, on any event loop.
        """
        _check_may_wait("flush")
        if timeout is None:
            timeout = self._config.stop_timeout
        if timeout < 0:
            raise ValueError(f"timeout must not be negative: {timeout}")
        with self._lock:
            told = [t for t in self._tasks.values() if t.stop.is_set()]
        interrupt = self._flush(told, time.monotonic() + timeout)
        if interrupt is not None:
            try:
                raise interrupt
            finally:
                del interrupt  # its traceback holds this frame

    async def aflush(self, timeout: float | None = None) -> None:
        """flush(), on any event loop, which runs meanwhile."""
        await asyncio.to_thread(self.flush, timeout)

    def _flush(self, told: list[_Task], deadline: float) -> BaseException | None:
        """Wait until *deadline* for *told*, then hard-stop those still running:
        one still running the config's kill_timeout later is lost, a thread at
        once. Returns the first interrupt an end function raised as one was."""
        # Told to stop, one still pending ends now, not when its gate lets it
        self._end_pending(told)
        # One lost meanwhile, by a kill, has ended: it is not waited for either
        late = _unjoined(told, deadline, self._ends_within)
        for t in late:
            t.hard_stop()
        threads = [t for t in late if t.kind is TaskKind.THREAD]
        others = [t for t in late if t.kind is not TaskKind.THREAD]
        killed_by = time.monotonic() + self._config.kill_timeout
        interrupt = self._lose_each(threads)
        left = _unjoined(others, killed_by, self._ends_within)
        for t in others:
            if t not in left and not t.lost:
                self._lg.warning(
                    "task ended by its hard stop",
                    extra={"task_id": t.id, "task_name": t.name},
                )
        losing = self._lose_each(left)
        return interrupt or losing

    def _ends_within(self, t: _Task, timeout: float) -> bool:
        """Block up to *timeout* seconds until *t* has ended, or is lost; False
        if it has not."""
        return self._block(t, t.ended, timeout, None)

    def _lose_each(self, tasks: list[_Task]) -> BaseException | None:
        """Lose each of *tasks*, but end one whose call has not begun as
        stopped; returns the first exception one raised, an interrupt from an
        end function, None if none did."""
        interrupt: BaseException | None = None
        for t in tasks:
            try:
                if not t.call_off():
                    self._lose(t)
            except BaseException as e:
                interrupt = interrupt or e
        return interrupt

    def _kill_after(self, t: _Task, timeout: float) -> None:
        """Task._kill_after(): kill *t* if still running *timeout* seconds on,
        on an rt-io timer, which a held loop does not delay. Dropped once rt-io
        has stopped: shutdown() hard-stops instead."""
        self._unless_ended(t, timeout, functools.partial(self._kill, t))

    def _unless_ended(self, t: _Task, delay: float, fn: Callable[[], None]) -> None:
        """Call *fn* on rt-io *delay* seconds on, unless *t* has ended by then.
        Dropped once rt-io has stopped."""
        io = self._io
        if io is None:
            return
        timer = io.call_at(time.monotonic() + delay, fn)

        def forget() -> None:
            timer.cancel()

        self._at_end(t, forget)

    def _cancel(self, t: _Task) -> None:
        """Task.cancel(): set *t*'s stop and cancel its call. One still
        pending is discarded, without waiting for a slot."""
        if self._end_pending([t]):
            return
        t.cancel()

    def _kill(self, t: _Task) -> None:
        """Task.kill(): hard-stop *t*. One still running the config's
        kill_timeout later is lost; a thread, which nothing ends, at once. One
        still pending is discarded, without waiting for a slot; one whose call
        has not begun ends as stopped."""
        if self._end_pending([t]):
            return
        t.hard_stop()
        if t.call_off():
            return
        if t.kind is TaskKind.THREAD:
            self._lose(t)
        else:  # once rt-io has stopped, shutdown() loses it
            lose = functools.partial(self._lose, t)
            self._unless_ended(t, self._config.kill_timeout, lose)

    def _lose(self, t: _Task) -> None:
        """Declare *t*, still running after its hard stop, lost: it has ended
        for the runtime, with a TaskLostError, and its call is left running.
        Not one that ended meanwhile, or is lost already."""
        with self._lock:
            if self._tasks.pop(t.id, None) is not t:
                return
            t.lost, t.lost_at = True, time.monotonic()
            self._begin_report(t)
        try:
            # Before the end is reported: a wait it wakes finds this settled,
            # and neither a late end nor a late placement changes it
            t.never_accepted(TaskLostError(t.id))
            self._report_loss(t)
        finally:
            self._finish_report(t)

    def _report_loss(self, t: _Task) -> None:
        """*t* is lost: log it, and report its end."""
        self._lg.warning("task lost", extra={"task_id": t.id, "task_name": t.name})
        try:
            self._report_end(t)
        finally:  # whatever it raises: an end function's Ctrl-C
            self._send_late(t)  # if its call has ended meanwhile

    # -- shutdown -----------------------------------------------------------

    def shutdown(self, timeout: float | None = None) -> None:
        """Tell every task to stop, flush(*timeout*), and close the runtime.

        The runtime is closed whatever the tasks did, and one a hard stop did
        not end is lost: see Task.lost. A second call returns at once.

        Raises:
            RuntimeError: If called in a coroutine, on any event loop.
        """
        _check_may_wait("shutdown")
        if timeout is None:
            timeout = self._config.stop_timeout
        if timeout < 0:
            raise ValueError(f"timeout must not be negative: {timeout}")
        deadline = time.monotonic() + timeout
        with self._lock:
            if not self._started_runtime or self._closing:
                return
            self._closing = True
            running = list(self._tasks.values())
        self._on_close()
        interrupt: BaseException | None = None
        try:
            interrupt = self._cancel_all(running)
            losing = self._flush(running, deadline)
            interrupt = interrupt or losing
            self._drain_sends(deadline)
        finally:
            # A second shutdown() returns at once: the runtime is closed
            # whatever the stops and the flush raised
            self._close(deadline)
        if interrupt is not None:
            try:
                raise interrupt
            finally:
                del interrupt  # its traceback holds this frame

    async def ashutdown(self, timeout: float | None = None) -> None:
        """shutdown(), on an event loop other than the runtime's, which runs meanwhile.

        Raises:
            RuntimeError: If called by a task on the runtime's own loop.
        """
        if self._host.on_loop_thread():
            raise RuntimeError("a task cannot await the shutdown of its own loop")
        await asyncio.to_thread(self.shutdown, timeout)

    def _close(self, deadline: float) -> None:
        """Stop the loop, then rt-io, then the relay, each however the last ended."""
        try:
            self._host.stop(max(0.0, deadline - time.monotonic()))
        finally:
            try:
                self._stop_io(deadline)
            finally:
                fork.ended(self)
                self._relay.close(max(IO_STOP_FLOOR, deadline - time.monotonic()))

    def _on_close(self) -> None:
        """Called once as shutdown() begins. Nothing here."""

    def _cancel_all(self, running: list[_Task]) -> BaseException | None:
        """Set the runtime's stop and cancel each of *running*; returns the
        first interrupt that came meanwhile, None if none did."""
        interrupt: BaseException | None = None
        # Every stop before any cancel: sending a cancel lets other threads
        # run, and a task not begun by then must find its own stop set
        stops = [self._root.set, *(t.stop._mark for t in running)]
        wakes = (t.stop.set for t in running)  # if an interrupt cut its cancel short
        for step in [*stops, *(t.stop_with_runtime for t in running), *wakes]:
            try:
                step()
            except BaseException as e:
                interrupt = interrupt or e
        return interrupt

    def _stop_io(self, deadline: float) -> None:
        """Stop rt-io by *deadline*, if this runtime owns it. Nothing here."""
