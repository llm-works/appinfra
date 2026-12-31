# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every runtime is, the root's (Runtime) and a process task's child's
(_InChildRuntime): it spawns tasks on its event loop or on threads of their
own, reports their ends, and stops them."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import math
import threading
import time
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, Self

from ...log import Logger, LoggerFactory
from ...stop import StopLike
from ...time import delta_str, since, start
from ..chan import Chan, fork
from ..chan.deadline import check_valid
from ..chan.io import IO, Timer
from ..chan.stop import StopSignal
from ..chan.waiter import check_off_io
from ..config import Config
from ..errors import NotRunningError, RuntimeFailedError
from ..relay import THREAD_NAME as LOG_THREAD
from ..relay import ThreadRelay
from .args import _lg_suffix, _task_name, _task_target
from .callables import _check_has_result, _makes_coroutine
from .cancel.node import Branch, was_reached
from .cancel.reach import Reach
from .cancel.refusal import Cancelled, with_cancel
from .cancel.steps import Step, run_each
from .cancel.timeout import FlatTimeout, TimeoutContext, TimeoutPolicy, policy_of
from .cancel.tree import Tree
from .delivery import Delivery
from .ending import Ending
from .gate import Gates, put_back, take_gates
from .ids import TaskIds
from .loop import LoopHost, _LoopTask
from .shutdown import KILL_SHARE, STAGE_TIMEOUT, _joined, _left
from .task import (
    Binding,
    H,
    Target,
    Task,
    TaskDone,
    _in_task,
    _spawn_in,
    _Task,
)
from .thread import _ThreadTask

if TYPE_CHECKING:  # A cycle: a Scope is made on a runtime
    from ..scope import Scope

# The thread that stops the tasks of a runtime that failed (_fail())
FAIL_THREAD = "appinfra-rt-fail"


def _check_may_wait(call: str) -> None:
    """Refuse Runtime.*call*(), which blocks, in a coroutine on any event loop
    and on a runtime's I/O thread."""
    if asyncio._get_running_loop() is not None:
        raise RuntimeError(
            f"Runtime.{call}() would block the event loop; await a{call}()"
        )
    check_off_io(f"Runtime.{call}()")


class _Runtime:
    """A runtime, as the root's and a child's share it; they differ in _ROOT
    and the overrides: _task_for(), _on_close() and _stop_io()."""

    # The root's: its shutdown is logged at debug, a child's at trace
    _ROOT = False

    def __init__(self, lg: Logger, config: Config) -> None:
        """A runtime not yet running, configured by *config*."""
        self._lg, self._config, self._host = lg, config, LoopHost()
        # The process's rt-io for this runtime's links: the root's makes and
        # stops it, a child's is the child's
        self._io: IO | None = None
        # Where the records the children log are handled; its thread, if it
        # has one, starts with the first process task. Closed after rt-io
        self._relay = ThreadRelay(lg, functools.partial(self._fail, LOG_THREAD))
        # Set by the runtime's cancel() or kill(); in a process task's child, that task's
        # stop: a task spawned once it is set starts stopped
        self._root = StopSignal()
        self._lock = threading.Lock()  # guards everything below
        # The tasks not yet launched, by id: each waits for a gate (gate.py)
        self._pending: dict[int, _Task] = {}
        self._ids = TaskIds(0)  # the root's block; a child's runtime gets its own
        self._init_end()
        # The TaskDones sent on done channels; join() waits for those under way
        self._delivery = Delivery(lg, self._host, self._lock)
        # The tasks' ends: their waits, what is called at them, their report
        self._ending = Ending(lg, self._lock, self._delivery, self._drop)
        # The tasks still running, and every cancel and kill of them. Kept for
        # the last there: the runtime's spawner and its workers (_ends_last())
        self._tree = self._new_tree()
        # One bound method every task reports its end to, not one per task
        self._end_hook = self._ending.on_end

    def _new_tree(self) -> Tree:
        """An empty tree on the runtime's lock, its ends and its rt-io."""
        return Tree(
            self._lg,
            self._lock,
            self._config,
            self._ending,
            call_at=self._call_at,
            end_pending=self._end_pending,
        )

    def _init_end(self) -> None:
        """The state of the runtime's end, which the lock guards: cancel(),
        kill() and a failure begin it, join() completes it."""
        # _closing: a cancel(), a kill() or the runtime's failure has begun its
        # end (_check_open()); _close_claimed: a join() has begun to close it
        self._started_runtime = self._closing = self._close_claimed = False
        # The end has reached its spawner too: no worker is started any more
        self._closing_system = False
        # When the last stage of its close begun is to end (_next_stage())
        self._stage_ends = 0.0
        # Set, with when, by the first cancel(), kill() or failure: join() waits
        # for it; _closed, once a join() has closed the runtime
        self._end_asked, self._end_asked_at = StopSignal(), 0.0
        self._closed = threading.Event()
        # What the runtime's first cancel gave its tasks, FlatTimeout(0) once killed:
        # join() cancels with it a task no cancel reached (Tree.cancel_strays())
        self._end_policy: TimeoutPolicy | None = None
        # The thread of its own that died, and what it died of (_fail())
        self._failure: tuple[str, BaseException] | None = None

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
        scope: Scope[H] | None = None,
    ) -> H:
        """Call *fn*(*args*) as a task, where *target* says.

        Args:
            done: A channel the task's TaskDone is sent on, besides any wait.
            target: LOCAL calls *fn* on the loop if async, else on a thread.
                SCHED leaves the place to the runtime's spawner, or in a
                Scheduler's worker to that Scheduler. ISOLATED calls *fn* in a child
                process: arguments and outcome are pickled. None is the
                runtime config's default_target.
            derive_lg: Suffix of a logger of the task's own, as this_task().lg.
            scope: The Scope the task belongs to: stopped and waited for with
                it, and of its task_type. None is none.

        Raises:
            NotRunningError: If the runtime is not running; a RuntimeError.
            RuntimeError: In a process forked while a runtime ran.
            StoppedError: If *scope* takes no more tasks.
            TypeError: If *fn* is the spawner's to place and does not pickle.
            ValueError: For SCHED with no Scheduler to place it: the runtime
                has no spawner, and this is not a Scheduler's worker.
        """
        return _spawn_in(scope, self, (fn, args, name, done, target, derive_lg))

    def _spawn_for(
        self,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
    ) -> Task:
        """spawn(), for a task whose this_task() spawns through *binding*.
        *task_id* is its id if not None: one no other task has."""
        call = (binding, fn, args, name, done, target, derive_lg, task_id)
        return self._spawn_as(*call)

    def _spawn_as(
        self,
        binding: Binding,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        name: str | None,
        done: Chan[TaskDone] | None,
        target: Target | None,
        derive_lg: str | None,
        task_id: int | None = None,
        *,
        context_id: int | None = None,
        held_by: Branch[Any] | None = None,
    ) -> Task:
        """_spawn_for(); this_task() in the task gives *context_id* for its id
        if not None, in place of the one the runtime holds it by. *held_by* is
        as for _admit()."""
        name = _task_name(name)
        derive_lg = _lg_suffix(derive_lg)
        target = _task_target(target, Target.LOCAL)
        _check_has_result(fn)

        def make(_: Callable[[_Task], None], task_id: int, stop: StopSignal) -> _Task:
            # e.g. derive_lg's name held by a library's logger: raises
            call = (task_id, name, fn, args, stop, target, derive_lg)
            t = self._task_for(*call, binding)
            if context_id is not None:
                t.known_as(context_id)
            return t

        return self._admit(make, task_id, done, binding, held_by)

    def _admit(
        self,
        make: Callable[[Callable[[_Task], None], int, StopSignal], _Task],
        task_id: int | None,
        done: Chan[TaskDone] | None,
        binding: Binding,
        held_by: Branch[Any] | None = None,
    ) -> Task:
        """Take the task *make*(on_end, id, stop) makes among the runtime's,
        bound to *binding*, and launch it, once it has passed the gates of the
        spawn under way; its id is *task_id* if not None. *on_end* is what the
        task reports its end to. The Scope that holds it is *held_by*, or if
        None, *binding* if that is one."""
        fork.check()
        gates = take_gates()  # before the task is made: it does not inherit them
        try:
            t, late = self._register(make, task_id, done, binding, held_by, gates)
        except BaseException:
            put_back(gates)
            raise
        if late:
            self._cancel_late(t)
        task = Task._of(self, t)
        if gates is not None:
            gates.run(task, functools.partial(self._launch_pending, t))
        return task

    def _register(
        self,
        make: Callable[[Callable[[_Task], None], int, StopSignal], _Task],
        task_id: int | None,
        done: Chan[TaskDone] | None,
        binding: Binding,
        held_by: Branch[Any] | None,
        gates: Gates | None,
    ) -> tuple[_Task, bool]:
        """Make _admit()'s task and enter it among the runtime's; whether it
        comes after a cancel too."""
        stop = StopSignal()
        with self._lock:
            last = self._ends_last(binding)
            held_by = self._claim(binding, held_by)
            self._check_open(held_by, last)
            assert self._io is not None  # set as the runtime starts
            task_id = self._ids.take() if task_id is None else task_id
            t = make(self._end_hook, task_id, stop)
            t.bind(binding, self._io.call_soon)
            if gates is not None:
                # Last of what may refuse the task: a slot taken for it here is
                # never handed back unused, which would launch another task,
                # and that takes this lock
                gates.admit(task_id)
            t.done_chan, t.held_by = done, held_by
            return t, self._add(t, last=last, pending=gates is not None)

    def _add(self, t: _Task, *, last: bool, pending: bool) -> bool:
        """Under the lock: enter *t* among the tasks, launched, or kept for its
        gates if *pending*. True if it comes after a cancel, its stop set."""
        # Under the lock: once the runtime's stop is set, what cancels its
        # tasks finds this one, or it starts stopped
        if late := not last and self._is_late(t.held_by):
            t.stop.set()
        self._tree.add(t, t.held_by, last=last)
        # Under the lock, so the runtime's cancel() never finds a task here neither
        # launched nor pending
        if pending:
            self._keep_pending(t)
        else:
            self._launch(t)
        return late

    def _is_late(self, scope: Branch[Any] | None) -> bool:
        """Whether a task of *scope* comes after the cancel that would reach
        it: not if a scope around it is still to tell it."""
        return self._root.is_set() and not self._tree.untold(scope)

    def _cancel_late(self, t: _Task) -> None:
        """Cancel *t*, spawned once the runtime's stop was set: here none
        is, the spawn refused once a cancel or kill has begun."""

    def _task_for(
        self,
        task_id: int,
        name: str | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        stop: StopSignal,
        target: Target,
        derive_lg: str | None,
        binding: Binding,
    ) -> _Task:
        """The task for *fn*: on the loop if it makes a coroutine, else on a
        thread. *binding* is what its this_task() spawns through."""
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
            self._drop(t)
            t.stop.set()
            raise

    def _claim(
        self, binding: Binding, held_by: Branch[Any] | None
    ) -> Branch[Any] | None:
        """The Scope that holds a task bound to *binding*, as _admit() has it,
        or None; bound to this runtime, under the lock, before the task is
        made: RuntimeError if it is another runtime's."""
        scope = binding if held_by is None else held_by
        if not isinstance(scope, Branch):
            return None
        self._tree.claim(scope)
        return scope

    def _ends_last(self, binding: Binding) -> bool:
        """Whether a task bound to *binding* is ended after all others
        (_stop_system()): a worker of the runtime's spawner. None is here."""
        return False

    def _check_open(self, scope: Branch[Any] | None, last: bool) -> None:
        """Refuse a task of *scope*, or if None of the runtime itself, *last*
        as _ends_last() has it, under the lock: NotRunningError once the
        runtime's end has reached what it belongs to, or if it runs not yet."""
        if not self._closing:
            is_open = self._started_runtime
        elif last:
            is_open = not self._closing_system
        else:
            is_open = self._failure is None and self._tree.takes(scope)
        if not is_open:
            raise self._not_running()

    def _keep_pending(self, t: _Task) -> None:
        """Keep *t* pending, under the lock: placed once it is launched."""
        self._pending[t.id] = t
        if t.accepted_at_spawn:
            t.acceptance = None

    def _launch_pending(self, t: _Task, refused: Exception | None = None) -> bool:
        """Launch *t* if it is pending, or discard it if stopped or cancelled;
        False if it is not pending. One that fails to launch, or that a gate
        *refused*, ends with that error. Never raises: a gate calls it."""
        with self._lock:
            if self._pending.pop(t.id, None) is not t:
                return False
            error: Exception | None = None
            # Cancelled: reached by a cancel whose steps are still under way
            if not t.stop.is_set() and not was_reached(t):
                error = self._launched(t) if refused is None else refused
                if error is None:
                    return True
        # Not under the lock: the end is reported here
        if error is None:
            t.stop.set()  # a cancel's own may be still to come
            self._discard(t)
        elif t._never_called():
            t.end_unlaunched(error)
        else:  # a kill ended it meanwhile: only its join() is still to be told
            self._discard(t)
        return True

    def _launched(self, t: _Task) -> Exception | None:
        """Launch *t*, no longer pending, under the lock; the error its launch
        failed with, if it did."""
        if t.accepted_at_spawn:  # placed now
            t.accept()
        try:
            self._launch(t)
        except Exception as e:
            return e
        return None

    def _refuse(self, t: _Task, error: Exception) -> None:
        """Task._refuse()."""
        self._launch_pending(t, error)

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

    def _end_pending(self, t: _Task) -> bool:
        """End *t* without its call, its stop set, if it is still pending;
        False if it is not."""
        if t.id not in self._pending:  # read unlocked: _launch_pending() decides
            return False
        t.stop.set()
        return self._launch_pending(t)

    # -- a task's waits: Task.wait(), await task, Task.detach() --------------

    def _wait(self, t: _Task, timeout: float | None) -> Any:
        """Task.wait()."""
        return self._ending.wait(t, timeout)

    def _join(self, t: _Task, timeout: float | None, stop: StopLike | None) -> bool:
        """Task.join()."""
        return self._ending.join(t, timeout, stop)

    def _await(self, t: _Task) -> Coroutine[Any, Any, Any]:
        """``await task``."""
        return self._ending.await_(t)

    def _ajoin(self, t: _Task, timeout: float | None) -> Coroutine[Any, Any, bool]:
        """``await task.ajoin()``."""
        return self._ending.ajoin(t, timeout)

    def _wake_when_ended(
        self, t: _Task, wake: Callable[[], None]
    ) -> Callable[[], None]:
        """Call *wake* once *t* is marked ended; returns what unregisters it."""
        return self._ending.wake_when_ended(t, wake)

    def _when_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Task._when_ended()."""
        return self._ending.when_ended(t, fn)

    def _when_returned(self, t: _Task, fn: Callable[[], None]) -> None:
        """Task._when_returned()."""
        self._ending.when_returned(t, fn)

    def _tell_end(self, t: _Task, fn: Callable[[TaskDone], None]) -> Callable[[], None]:
        """Task._on_end()."""
        return self._ending.tell_end(t, fn)

    def _detach(self, t: _Task) -> None:
        """Task.detach()."""
        self._ending.detach(t)

    def _drop(self, t: _Task) -> bool:
        """Take *t* out of the runtime's tasks, under the lock; False if it
        was no longer there."""
        return self._tree.drop(t)

    def _ends_within(self, t: _Task, timeout: float | None) -> bool:
        """Block up to *timeout* seconds, None without a bound, until *t* has
        ended, or is lost; False if it has not."""
        return self._ending.block(t, t.ended, timeout, None)

    # -- a task's stop: Task.cancel(), Task.kill() --------------------------

    def _new_cancel(self, timeout: float | TimeoutPolicy | None) -> Reach:
        """The cancel *timeout*, a cancel()'s argument, asks for: from now."""
        return Reach.asked(timeout, self._tree.default)

    def _cancel_below(self, t: _Task, cancel: Reach | TimeoutContext) -> None:
        """Task.cancel()."""
        self._tree.cancel(t, cancel)

    def _kill_below(self, t: _Task) -> None:
        """Task.kill()."""
        self._tree.kill(t)

    def _call_at(self, when: float, fn: Callable[[], None]) -> Timer | None:
        """Call *fn* on rt-io once time.monotonic() reaches *when*; None, and
        no call, before the runtime has an rt-io."""
        return None if self._io is None else self._io.call_at(when, fn)

    # -- cancel, kill, join -------------------------------------------------

    def cancel(self, timeout: float | TimeoutPolicy | None = None) -> Self:
        """Take no more tasks, and cancel every task but the spawner and its
        workers, which join() ends, as Task.cancel(*timeout*) does: the runtime
        is no level of its own, so each task spawned on it gets *timeout*
        itself. Final once started: a spawn then raises NotRunningError; before
        start() it does nothing, as kill() and join(). Returns at once."""
        policy = policy_of(timeout, self._tree.default)
        if self._begin_end(policy):
            try:
                self._cancel_tree(policy)
            finally:
                self._wake_join()
        return self

    def kill(self) -> Self:
        """Take no more tasks, and kill every task as Task.kill() does, the
        spawner and its workers too; returns at once."""
        if self._begin_end(FlatTimeout(0.0), replace=True):
            try:
                self._tree.kill_all(self._root.set)
            finally:
                self._wake_join()
        return self

    def join(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the runtime to end: for a cancel(),
        a kill() or its failure, then for every task to end or be lost, and
        then close it: its spawner, then its threads, within a second in all,
        past *timeout* if need be. True once closed, or if never started. A
        later call returns at once, unless an interrupt cut the first short:
        it then waits for the tasks still running, one with a deadline lost
        a little past its kill_timeout, one without (cancel(math.inf)) until
        it ends of itself.

        Raises:
            RuntimeError: If called in a coroutine, on any event loop.
            RuntimeFailedError: If the runtime has failed, from each call once
                it is closed.
        """
        return self._join_runtime(timeout, kill=False)

    def _join_runtime(self, timeout: float | None, *, kill: bool) -> bool:
        """join(); with *kill*, an interrupt in the wait for the tasks kills
        those still running, and waits for each to end or be lost, before
        the runtime is closed and the interrupt goes on."""
        _check_may_wait("join")
        check_valid(timeout)
        end_by = math.inf if timeout is None else time.monotonic() + timeout
        if not self._started_runtime:
            return True
        if not self._end_asked.wait(_left(end_by)):
            return False
        try:
            if not self._tasks_ended(end_by):
                return False
        except BaseException as e:  # Ctrl-C in the wait: closed all the same
            try:
                if kill and isinstance(e, KeyboardInterrupt):
                    self._kill_on_interrupt_and_wait()
            finally:
                self._close_once()
            raise
        self._close_once()
        self._raise_failure()
        return True

    def _kill_on_interrupt_and_wait(self) -> None:
        """Kill the tasks still running, and wait for each to end or be lost:
        its kill_timeout at most, a thread at once."""
        self._kill_on_interrupt()
        self._tasks_ended(math.inf)

    def _kill_on_interrupt(self) -> None:
        """An interrupt cut the end's wait short: kill the tasks still running."""
        with self._lock:
            others = self._tree.others()
            running = [t for t in others if not t.ended and not _in_task(t)]
        self._lg.warning(
            "interrupted while stopping: killing the tasks still running",
            extra={"tasks": [t.name or t.id for t in running]},
        )
        self.kill()

    async def ajoin(self, timeout: float | None = None) -> bool:
        """join(), on an event loop other than the runtime's, which runs meanwhile.

        Raises:
            RuntimeError: If called by a task on the runtime's own loop.
        """
        if self._host.on_loop_thread():
            raise RuntimeError("a task cannot await the end of its own loop")
        return await asyncio.to_thread(self.join, timeout)

    def _end(
        self, timeout: float | TimeoutPolicy | None = None, *, announce: bool = False
    ) -> None:
        """cancel(*timeout*), then join(): the runtime is closed also once the
        cancel raised an interrupt, which goes on in place of a failure. An
        interrupt in the cancel or the join kills the tasks still running.
        *announce*, after a first interrupt, first logs that a second kills."""
        try:
            if announce:  # in the try: a second Ctrl-C at the prompt kills
                self._lg.info("interrupted: stopping in order; interrupt again to kill")
            self.cancel(timeout)
        except BaseException as e:
            self.cancel(timeout)  # if cut short before it asked for the end
            if isinstance(e, KeyboardInterrupt):
                self._kill_on_interrupt()
            with contextlib.suppress(RuntimeFailedError):
                self._join_runtime(None, kill=True)
            raise
        self._join_runtime(None, kill=True)

    async def _aend(self) -> None:
        """_end(), in a coroutine: the event loop runs meanwhile."""
        try:
            self.cancel()
        except BaseException as e:
            self.cancel()  # if cut short before it asked for the end
            if isinstance(e, KeyboardInterrupt):
                self._kill_on_interrupt()
            with contextlib.suppress(RuntimeFailedError):
                await self._ajoin_or_kill()
            raise
        await self._ajoin_or_kill()

    async def _ajoin_or_kill(self) -> None:
        """ajoin(); cancelled or interrupted meanwhile, as by a second Ctrl-C
        under asyncio.run, it kills the tasks still running: the join, on its
        thread, then ends within their kill_timeout."""
        try:
            await self.ajoin()
        except (asyncio.CancelledError, KeyboardInterrupt):
            self._kill_on_interrupt()
            raise

    def _begin_end(self, policy: TimeoutPolicy, replace: bool = False) -> bool:
        """Begin to refuse spawns (_check_open()), and record *policy* for join()
        unless one was (*replace*: a kill's all the same); False, doing neither, if
        the runtime never started. The caller wakes join() (_wake_join())
        once its end has reached every task."""
        with self._lock:
            if not self._started_runtime:
                return False
            self._closing = True
            self._closing_system = self._closing_system or replace
            if replace or self._end_policy is None:
                self._end_policy = policy
        return True

    def _wake_join(self) -> None:
        """Let join() go on, the end asked for: after the tasks are marked or
        killed, so Tree.cancel_strays() finds only those the tree misses."""
        if not self._end_asked.is_set():
            self._end_asked_at = start()  # the clock of the since() the log takes
            self._end_asked.set()

    def _cancel_tree(self, policy: TimeoutPolicy) -> None:
        """Mark every task with its deadline as *policy* reaches it from the
        top, then stop them all, the runtime's own stop first."""
        self._tree.stop_all(policy, self._root.set)

    def _tasks_ended(self, end_by: float) -> bool:
        """Wait until *end_by* for every task, those of the tree a task held
        on its way out included, to end or be lost; False if one still runs.
        The caller's own task, if any, is not waited for, nor are the spawner
        and its workers, ended after them (_stop_system())."""
        while True:
            with self._lock:
                # One ended, or lost, still found is in a tree that disagrees
                # with its table (Tree.check()): never waited for again
                walked = self._tree.others()
                running = [t for t in walked if not t.ended and not _in_task(t)]
            if not running:
                return True
            strays = [t for t in running if not self._tree.untold(t.held_by)]
            self._tree.cancel_strays(strays, self._end_policy)
            for t in running:
                if not self._ended_by(t, end_by):
                    return False

    def _ended_by(self, t: _Task, end_by: float) -> bool:
        """Wait until *end_by* for *t*'s end. One still running STAGE_TIMEOUT
        after rt-io's timer would have lost it, its deadline and kill_timeout
        on, is lost here: that timer is gone, as on rt-io's death."""
        backstop = self._tree.lost_by(t) + STAGE_TIMEOUT
        if _joined(t, min(end_by, backstop), self._ends_within):
            return True
        if time.monotonic() < backstop:  # end_by came first
            return False
        self._tree.give_up(t)
        return True

    def _close_once(self) -> None:
        """Close the runtime, unless another join() has begun to: then wait
        until it has."""
        with self._lock:
            closer, self._close_claimed = not self._close_claimed, True
        if not closer:
            self._closed.wait()
            return
        try:
            self._close_after_tasks()
        finally:
            self._closed.set()

    def _close_after_tasks(self) -> None:
        """The tasks have ended: the spawner, then the drain, the loop, rt-io
        and the relay, a stage each (_next_stage()); then the log."""
        took = {"tasks": since(self._end_asked_at)}
        self._stage_ends = time.monotonic()
        try:
            self._on_close()
            self._stage("workers", self._stop_system, self._lg.warning, took)
            began = start()
            self._delivery.drain(time.monotonic() + self._next_stage())
            self._stage_ended("drain", began, took)
        finally:
            self._close(took)
        self._log_shutdown(self._end_asked_at, took)
        self._tree.check()

    def _next_stage(self) -> float:
        """Begin the next stage of the close: the seconds it has, STAGE_TIMEOUT
        and what those before it left of theirs."""
        now = time.monotonic()
        # From now after one that overran: it takes nothing from this one
        self._stage_ends = max(self._stage_ends, now) + STAGE_TIMEOUT
        return self._stage_ends - now

    def _stop_system(self, timeout: float) -> bool:
        """Stop the runtime's spawner and its workers, and wait *timeout*
        seconds at most; one still running then is lost. False if one was."""
        with self._lock:
            self._closing_system = True
            system = self._tree.last()
        if not system:
            return True
        end_by = time.monotonic() + timeout
        # Killed in time for that to end it within the stage
        policy = FlatTimeout(
            timeout * (1 - KILL_SHARE), kill_timeout=timeout * KILL_SHARE
        )
        self._tree.stop_last(policy)
        late = [t for t in system if not _joined(t, end_by, self._ends_within)]
        # Not give_up(): lost even if its call has not begun, as nothing waits
        # again for one whose end is still under way
        for t in late:
            t.hard_stop()
            self._tree.lose(t)
        return not late

    def _close(self, took: dict[str, float]) -> None:
        """Stop the loop, then rt-io, then the relay, each however the last
        ended, waiting a stage for each: one still running then is logged,
        and not waited for further."""
        try:
            # A lost coroutine on it may keep it running
            self._stage("loop", self._host.stop, self._lg.warning, took)
        finally:
            try:
                self._stage("rt-io", self._stop_io, self._lg.error, took)
            finally:
                fork.ended(self)
                # A slow log handler may keep it running
                self._stage("relay", self._relay.close, self._lg.warning, took)

    def _stage(
        self,
        stage: str,
        stop: Callable[[float], bool],
        overran: Callable[..., None],
        took: dict[str, float],
    ) -> None:
        """Run *stop*, given the next stage's time; log its end, or with
        *overran* if it still runs then."""
        began, timeout = start(), self._next_stage()
        if stop(timeout):
            self._stage_ended(stage, began, took)
            return
        took[stage] = since(began)
        overran(
            "shutdown stage not ended in time",
            extra={"stage": stage, "after": took[stage], "timeout": timeout},
        )

    def _stage_ended(self, stage: str, began: float, took: dict[str, float]) -> None:
        """Note in *took*, and log at trace, that *stage* of the shutdown,
        begun at *began*, has ended."""
        took[stage] = since(began)
        self._lg.trace(
            "shutdown stage ended", extra={"stage": stage, "after": took[stage]}
        )

    def _log_shutdown(self, began: float, took: dict[str, float]) -> None:
        """Log the shutdown, begun at *began*, with each stage's time *took*."""
        log = self._lg.debug if self._ROOT else self._lg.trace
        stages = {stage: delta_str(secs) for stage, secs in took.items()}
        log("runtime shutdown", extra={"after": since(began)} | stages)

    def _on_close(self) -> None:
        """Called once as join() begins to close the runtime. Nothing here."""

    def _stop_io(self, timeout: float) -> bool:
        """Stop rt-io, if this runtime owns it, waiting *timeout* seconds at
        most; False if it is still running. Nothing here."""
        return True

    # -- failure ------------------------------------------------------------

    def _fail(self, thread: str, cause: BaseException) -> None:
        """*thread*, of the runtime's own, died of *cause*: fail the runtime.
        Called on that thread as it ends, before it releases what waits on
        it: the tasks are stopped on a thread of their own, which waits for
        nothing here."""
        with self._lock:
            if self._failure is not None:
                return
            self._failure = (thread, cause)
            # A cancel or kill that came first has stopped the tasks already
            cancel = not self._closing
            self._closing = self._closing_system = True
        threading.Thread(
            target=self._failing,
            args=(thread, cause, cancel),
            name=FAIL_THREAD,
            daemon=True,
        ).start()

    def _failing(self, thread: str, cause: BaseException, cancel: bool) -> None:
        """The thread _fail() starts: cancel the tasks as cancel() does, if
        *cancel*, log the failure, then see each task end or be lost."""
        steps: list[Step] = [self._cancel_untold]
        if cancel and self._begin_end(self._tree.default):
            steps.insert(0, functools.partial(self._cancel_tree, self._tree.default))
        try:
            run_each(steps)
        except BaseException as e:  # an on_cancel()'s: no caller to raise it to
            self._lg.warning("cancel failed", extra={"exception": e})
        self._wake_join()  # also before start() marked the runtime started: no task
        self._lg.error(
            "runtime failed", extra={"io_thread": thread, "exception": cause}
        )
        # rt-io's timers may be gone, and a join() that began before one still
        # held was told waits for it without a bound
        self._tasks_ended(math.inf)

    def _cancel_untold(self) -> None:
        """Cancel each task no cancel has reached: one still held, as no timer
        tells it, and one that a tree that disagrees misses."""
        with self._lock:
            walked = self._tree.others()
        self._tree.cancel_strays(walked, self._end_policy)

    def _not_running(self) -> NotRunningError:
        """What spawn() raises on a runtime not running; under the lock."""
        if self._failure is None:
            error = NotRunningError("runtime is not running")
            if not self._closing:  # not started
                return error
            return with_cancel(error, Cancelled(self._tree, self._closing_system))
        thread, cause = self._failure
        error = RuntimeFailedError(thread)
        error.__cause__ = cause
        return error

    def _raise_failure(self) -> None:
        """Raise RuntimeFailedError if the runtime has failed."""
        with self._lock:
            error = self._not_running() if self._failure is not None else None
        if error is not None:
            raise error
