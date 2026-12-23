# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every runtime is, the root's (Runtime) and a process task's child's
(_InChildRuntime): it spawns tasks on its event loop or on threads of their
own, reports their ends, and stops them."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import math
import threading
import time
from collections.abc import Callable, Coroutine, Iterable
from typing import TYPE_CHECKING, Any, NamedTuple, Self

from ...log import Logger, LoggerFactory
from ...time import delta_str, since, start
from ..chan import Chan, fork
from ..chan.deadline import check_valid
from ..chan.io import IO
from ..chan.stop import StopSignal
from ..chan.waiter import StopLike, check_off_io
from ..config import Config
from ..errors import NotRunningError, RuntimeFailedError
from ..relay import THREAD_NAME as LOG_THREAD
from ..relay import ThreadRelay
from ..timeout import Flat, Reduced, TimeoutContext, TimeoutPolicy, policy_of
from .args import _lg_suffix, _task_name, _task_target
from .callables import _check_has_result, _makes_coroutine
from .deadlines import Deadlines, Entry
from .delivery import Delivery
from .ending import Ending
from .gate import run_gates, take_gates
from .ids import TaskIds
from .kind import TaskKind
from .loop import LoopHost, _LoopTask
from .node import (
    Branch,
    Found,
    Member,
    Node,
    add,
    find,
    find_from,
    find_joined,
    remove,
)
from .reach import Reach, due_at, give_times, set_heights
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
    # Set, under the lock, by a walk that found the tree and the tasks apart (_walk())
    _disagreed = False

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
        # The tasks still running, by id; a task keeps its own outcome
        self._tasks: dict[int, _Task] = {}
        self._node: Node[_Task] = Node(None)  # the same tasks as a tree
        # Those of them that run the others, in a tree apart: the runtime's
        # spawner and its workers, ended after all others (_stop_system())
        self._system: Node[_Task] = Node(None)
        # When a cancelled task still running is killed (cancel(timeout))
        self._deadlines = Deadlines()
        # Those of them not yet launched: each waits for a gate (gate.py)
        self._pending: dict[int, _Task] = {}
        self._ids = TaskIds(0)  # the root's block; a child's runtime gets its own
        self._init_end()
        # The TaskDones sent on done channels; join() waits for those under way
        self._delivery = Delivery(lg, self._host, self._lock)
        # The tasks' ends: their waits, what is called at them, their report
        self._ending = Ending(lg, self._lock, self._delivery, self._drop)
        # One bound method every task reports its end to, not one per task
        self._end_hook = self._ending.on_end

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
        # What the runtime's first cancel gave its tasks, Flat(0) once killed:
        # join() cancels with it a task no cancel reached (_cancel_strays())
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
        stop = StopSignal()
        with self._lock:
            root = self._root_of(binding)
            held_by = self._claim(binding, held_by)
            self._check_open(root, held_by)
            assert self._io is not None  # set as the runtime starts
            task_id = self._ids.take() if task_id is None else task_id
            t = make(self._end_hook, task_id, stop)
            t.bind(binding, self._io.call_soon)
            # Under the lock: once the runtime's stop is set, what cancels its
            # tasks finds this one, or it starts stopped
            if late := self._root.is_set() and root is self._node:
                stop.set()
            t.done_chan, t.held_by = done, held_by
            self._tasks[task_id] = t
            add(root, t, held_by, self._runs)
            # Under the lock, so the runtime's cancel() never finds a task here neither
            # launched nor pending
            if gates:
                self._keep_pending(t)
            else:
                self._launch(t)
        if late:
            self._cancel_late(t)
        task = Task._of(self, t)
        if gates:
            run_gates(gates, task, functools.partial(self._launch_pending, t))
        return task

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
        node = scope._node
        if node.rt is None:
            node.rt = self
        elif node.rt is not self:
            raise RuntimeError("the scope belongs to another runtime")
        return scope

    def _root_of(self, binding: Binding) -> Node[_Task]:
        """The root of the tree a task bound to *binding* is in: _system for a
        worker of the runtime's spawner. None is here."""
        return self._node

    def _check_open(self, root: Node[_Task], scope: Branch[Any] | None) -> None:
        """Refuse a task of *scope*, or if None of *root* itself, under the
        lock: NotRunningError once the runtime's end has reached what it
        belongs to, or if it runs not yet."""
        if not self._closing:
            is_open = self._started_runtime
        elif root is self._system:
            is_open = not self._closing_system
        else:
            is_open = self._failure is None and self._unreached(scope)
        if not is_open:
            raise self._not_running()

    def _unreached(self, scope: Branch[Any] | None) -> bool:
        """Under the lock: whether a task owns *scope*, or the nearest scope
        around it that one does, and no cancel has reached that task yet: the
        cancel under way then finds what joins the scope."""
        while scope is not None:
            owner = scope._owner_task()
            if owner is not None:
                held = self._runs(owner) or owner.held_in is not None
                return held and owner.cancelled is None
            scope = scope._outer()
        return False

    def _others(self) -> list[_Task]:
        """_walk(), without the runtime's spawner and its workers."""
        return [t for t in self._walk() if t.id not in self._system.tasks]

    def _walk(self) -> list[_Task]:
        """Every task in the tree, each once, under the lock, then any of the
        runtime's tasks it misses: if the two disagree, _check_tree() raises
        once the sweep is done."""
        walked = self._node.walk() + self._system.walk()
        seen = set(walked)
        if len(seen) == len(walked) == len(self._tasks) and all(
            self._tasks.get(t.id) is t for t in walked
        ):
            return walked
        self._disagreed = True
        once = list(dict.fromkeys(walked))  # in walk order, each once
        return once + [t for t in self._tasks.values() if t not in seen]

    def _check_tree(self) -> None:
        """Log, then AssertionError, if a walk found the tree and the runtime's
        tasks disagree: a bug in keeping them, raised once a sweep is done."""
        if self._disagreed:  # logged off the lock, and under python -O too
            self._lg.error("the tree and the runtime's tasks disagreed")
        assert not self._disagreed, "the tree and the runtime's tasks disagreed"

    def _runs(self, t: Member) -> bool:
        """True while *t* is among the runtime's tasks; under the lock."""
        return self._tasks.get(t.id) is t

    def _keep_pending(self, t: _Task) -> None:
        """Keep *t* pending, under the lock: placed once it is launched."""
        self._pending[t.id] = t
        if t.accepted_at_spawn:
            t.acceptance = None

    def _launch_pending(self, t: _Task) -> bool:
        """Launch *t* if it is pending, or discard it if stopped or cancelled;
        False if it is not pending. One that fails to launch ends with its
        error. Never raises: a gate calls it."""
        with self._lock:
            if self._pending.pop(t.id, None) is not t:
                return False
            error: Exception | None = None
            # Cancelled: reached by a cancel whose steps are still under way
            if not t.stop.is_set() and t.cancelled is None:
                if t.accepted_at_spawn:  # placed now
                    t.accept()
                try:
                    self._launch(t)
                    return True
                except Exception as e:
                    error = e
        # Not under the lock: the end is reported here
        if error is None:
            t.stop.set()  # a cancel's own may be still to come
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
        if self._tasks.pop(t.id, None) is not t:
            return False
        # Out of _tasks first: _runs() then says an owner it leaves has ended
        remove(self._system if t.id in self._system.tasks else self._node, t, t.held_by)
        return True

    def _ends_within(self, t: _Task, timeout: float | None) -> bool:
        """Block up to *timeout* seconds, None without a bound, until *t* has
        ended, or is lost; False if it has not."""
        return self._ending.block(t, t.ended, timeout, None)

    def _unless_ended(self, t: _Task, delay: float, fn: Callable[[], None]) -> None:
        """Call *fn* on rt-io *delay* seconds on, unless *t* has ended by then.
        Dropped once rt-io has stopped."""
        io = self._io
        if io is None:
            return
        timer = io.call_at(time.monotonic() + delay, fn)

        def forget() -> None:
            timer.cancel()

        self._ending.at_end(t, forget)

    def _cancel_below(self, t: _Task, cancel: Reach | TimeoutContext) -> None:
        """Task.cancel(): cancel *t* and every task of the scopes it owns, a
        level down each, also once *t* has ended; one still running at its
        deadline is killed."""
        if t.scopes:
            self._cancel_with(t, cancel)
        else:
            self._cancel_one(t, cancel)

    def _new_cancel(self, timeout: float | TimeoutPolicy | None) -> Reach:
        """The cancel *timeout*, a cancel()'s argument, asks for: from now."""
        return Reach.asked(timeout, self._stop_policy)

    @functools.cached_property
    def _stop_policy(self) -> Reduced:
        """What a cancel() without a timeout is given."""
        return stop_policy(self._config)

    def _kill_timeout(self, t: _Task) -> float:
        """Seconds *t* has to end after its hard stop: those of the cancel
        whose deadline it has, else the config's."""
        by = t.deadline_by
        given = None if by is None else by[1].kill_timeout
        return self._config.kill_timeout if given is None else given

    def _cancel_one(self, t: _Task, cancel: Reach | TimeoutContext) -> None:
        """_cancel_with() for a task that owns no scope, allocating nothing
        under the lock: a collection an allocation sets off would hold it."""
        ctx = cancel if isinstance(cancel, TimeoutContext) else cancel.context(t)
        interrupt = self._give_times((ctx,))
        # The time read once the policy has answered, however long it took
        entry = (due_at(ctx, time.monotonic()), t.id)
        ends = arm = False
        with self._lock:
            # Under the lock hold() takes: a scope held after this sees the
            # cancel as its task is spawned (Scope._cancelled_with())
            owns = bool(t.scopes)
            if not owns:
                t.cancelled = t.cancelled or ctx
                ends = not t.ended
                arm = ends and self._set_deadline(t, entry, ctx)
        self._arm(entry[0] if arm else None)
        if owns:  # one held since: the walk
            self._cancel_with(t, cancel, interrupt)
        elif interrupt is not None:
            run_each((functools.partial(self._cancel, t),) if ends else (), interrupt)
        elif ends:
            self._cancel(t)

    def _arm(self, at: float | None) -> None:
        """Arm rt-io's timer for the deadline *at*, unless None or the runtime
        has stopped (join() kills: _ended_by())."""
        if at is not None and self._io is not None:
            self._io.call_at(at, self._overran)

    def _kill_below(self, t: _Task) -> None:
        """Task.kill(): kill *t* and every task of the scopes it owns."""
        ctx = self._kill_reach().context(t)
        killed, interrupt = self._killed(lambda: find_from(t, ctx))
        run_each((functools.partial(self._kill, task) for task in killed), interrupt)

    def _kill_reach(self) -> Reach:
        """A kill, as it marks what it reaches: a cancel with no time left."""
        policy = Flat(0.0, kill_timeout=self._config.kill_timeout)
        return Reach.of(policy, self._stop_policy)

    def _killed(self, walk: Callable[[], Found[_Task]]) -> Marked:
        """The tasks *walk*, called under the lock, finds, for the caller to
        kill: each marked, as a cancel marks it."""
        with self._lock:
            found = walk()
            # The kill's own Flat: no one's code
            interrupt = self._give_times(found.contexts)
            return Marked(self._mark(found), interrupt)

    def _cancelled_below_node(self, node: Node[_Task], cancel: Reach) -> Marked:
        """Scope.cancel(): every task beneath the scope's *node*, marked and
        given its deadline, for the scope to cancel: its own as the cancel
        itself reaches them, as a scope is no level, those of the scopes they
        own a level down each."""
        return self._marked(lambda: find([node], cancel))

    def _killed_below_node(self, node: Node[_Task]) -> Marked:
        """Scope.kill(): every task beneath the scope's *node*, each marked as
        a cancel with no time left marks it, for the scope to kill."""
        return self._killed(lambda: find([node], self._kill_reach()))

    def _cancel_with(
        self,
        t: _Task,
        cancel: Reach | TimeoutContext,
        interrupt: BaseException | None = None,
    ) -> None:
        """Cancel *t* and what it owns, as _marked() marks them."""
        ctx = cancel if isinstance(cancel, TimeoutContext) else cancel.context(t)
        marked, interrupt = self._marked(lambda: find_from(t, ctx), interrupt)
        run_each((functools.partial(self._cancel, task) for task in marked), interrupt)

    def _marked(
        self, walk: Callable[[], Found[_Task]], interrupt: BaseException | None = None
    ) -> Marked:
        """The tasks *walk*, called under the lock, finds, for the caller to
        cancel: each marked, and to be killed if it still runs at its deadline.
        Marked once their policy has given them their time, asked off the lock
        as it is anyone's code; then so is what joined meanwhile."""
        marked: list[_Task] = []
        with self._lock:
            found = walk()
        while found.nodes or found.tasks:
            contexts = found.contexts
            set_heights(contexts)
            interrupt = self._give_times(contexts, interrupt)
            with self._lock:
                marked += self._mark(found)
                arm = self._set_deadlines(found.tasks)
                # Only those: a spawn after this finds the cancel, as marked
                found = find_joined(found)
            self._arm(arm)
        return Marked(marked, interrupt)

    def _give_times(
        self, contexts: Iterable[TimeoutContext], interrupt: BaseException | None = None
    ) -> BaseException | None:
        """give_times(); a policy that fails stops no cancel: it is logged,
        once for all of *contexts*. Nor does an interrupt: it is returned, to
        be raised once each task is cancelled."""
        failed = give_times(contexts, interrupt)
        if not isinstance(failed, Exception):
            return failed
        self._lg.warning("timeout policy failed", extra={"exception": failed})
        return None

    def _mark(self, found: Found[_Task]) -> list[_Task]:
        """Under the lock: mark what a cancel *found*, its time given; returns
        the tasks that still run."""
        # The first kept: a task that joins a reached scope later is
        # cancelled with it
        for node, at in found.nodes:
            if node.cancelled is None:
                node.cancelled = at
        for task, ctx in found.tasks:
            task.cancelled = task.cancelled or ctx
        return [task for task, _ in found.tasks if not task.ended]

    def _set_deadlines(
        self, reached: list[tuple[_Task, TimeoutContext]]
    ) -> float | None:
        """Under the lock: give each task *reached* the deadline of its context,
        now at the earliest, unless it has an earlier one; the deadline to arm
        a timer for, None if the one armed comes first."""
        now, arm = time.monotonic(), None
        for task, ctx in reached:
            if task.ended:
                continue
            deadline = due_at(ctx, now)
            if self._set_deadline(task, (deadline, task.id), ctx):
                arm = deadline
        return arm

    def _set_deadline(self, t: _Task, entry: Entry, ctx: TimeoutContext) -> bool:
        """Under the lock: *entry*'s deadline for *t*, that of *ctx*, unless
        it has an earlier one; True if a timer is to be armed for it."""
        if entry[0] >= t.deadline:  # math.inf, no deadline, among them
            return False
        t.deadline_by = entry[0], ctx
        t.deadline = entry[0]
        return self._deadlines.add(entry)

    def _still_due(self, at: float, task_id: int) -> bool:
        """Under the lock: the task *task_id* still runs, its deadline *at*."""
        t = self._tasks.get(task_id)
        return t is not None and not t.ended and t.deadline == at

    def _overran(self) -> None:
        """rt-io, a deadline's timer: kill each task still running at its
        deadline, unless an earlier one has come since, a batch at a time; arm
        the next."""
        with self._lock:
            due, arm = self._deadlines.due(time.monotonic())
            killed = [self._tasks[i] for at, i in due if self._still_due(at, i)]
        self._arm(arm)
        run_each(functools.partial(self._kill_overrun, t) for t in killed)

    def _kill_overrun(self, t: _Task) -> None:
        """Log that *t* overran its cancel's timeout, and kill it."""
        self._lg.warning(
            "task overran its cancel",
            extra={
                "task_id": t.id,
                "task_name": t.name,
                "timeout": None if (by := t.deadline_by) is None else by[1].timeout,
            },
        )
        self._kill(t)

    def _cancel(self, t: _Task) -> None:
        """Set *t*'s stop and cancel its call. One still pending is
        discarded, without waiting for a slot."""
        if self._end_pending([t]):
            return
        t.cancel()

    def _kill(self, t: _Task) -> None:
        """Hard-stop *t*. One still running its kill_timeout (_kill_timeout())
        later is lost; a thread, which nothing ends, at once. One
        still pending is discarded, without waiting for a slot; one whose call
        has not begun ends as stopped."""
        if self._end_pending([t]):
            return
        t.hard_stop()
        if t.call_off():
            return
        if t.lost_at_kill():
            self._lose(t)
        else:  # once rt-io has stopped, join() loses it
            with self._lock:  # its backstop (_ended_by()); no timer, no overrun
                t.deadline = min(t.deadline, time.monotonic())
            lose = functools.partial(self._lose, t)
            self._unless_ended(t, self._kill_timeout(t), lose)

    def _lose(self, t: _Task) -> None:
        """Declare *t*, still running after its hard stop, lost (Ending.lose()).
        A worker whose process is still being created leaves nothing running,
        as its kill comes once it is: no warning."""
        starting = t.id in self._system.tasks and t.kind is TaskKind.PROCESS
        starting = starting and t.process_detail().pid is None
        self._ending.lose(t, warn=not starting)

    # -- cancel, kill, join -------------------------------------------------

    def cancel(self, timeout: float | TimeoutPolicy | None = None) -> Self:
        """Take no more tasks, and cancel every task but the spawner and its
        workers, which join() ends, as Task.cancel(*timeout*) does: the runtime
        is no level of its own, so each task spawned on it gets *timeout*
        itself. Final once started: a spawn then raises NotRunningError; before
        start() it does nothing, as kill() and join(). Returns at once."""
        policy = policy_of(timeout, self._stop_policy)
        if self._begin_end(policy):
            try:
                self._cancel_tree(policy)
            finally:
                self._wake_join()
        return self

    def kill(self) -> Self:
        """Take no more tasks, and kill every task as Task.kill() does, the
        spawner and its workers too; returns at once."""
        if self._begin_end(Flat(0.0), replace=True):
            try:
                nodes, kill = (self._node, self._system), self._kill_reach()
                killed, interrupt = self._killed(lambda: find(nodes, kill))
                kills = (functools.partial(self._kill, t) for t in killed)
                run_each(itertools.chain([self._root.set], kills), interrupt)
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
            running = [t for t in self._others() if not t.ended and not _in_task(t)]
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
        killed, so its _cancel_strays() finds only those the tree misses."""
        if not self._end_asked.is_set():
            self._end_asked_at = start()  # the clock of the since() the log takes
            self._end_asked.set()

    def _cancel_tree(self, policy: TimeoutPolicy) -> None:
        """Mark every task with its deadline as *policy* reaches it from the
        top, then stop them all, the runtime's own stop first (_stop_each())."""
        cancel = Reach.of(policy, self._stop_policy)
        marked = self._cancelled_below_node(self._node, cancel)
        self._stop_each(marked, (self._root.set,))

    def _stop_each(
        self, marked: Marked, first: Iterable[Callable[[], None]] = ()
    ) -> None:
        """Call *first*, mark each stop of the *marked* tasks, then cancel
        each, then set each stop: sending a cancel lets other threads run, and
        a task not begun by then must find its own stop set."""
        running, interrupt = marked
        stops = [*first, *(t.stop._mark for t in running)]
        cancels = (functools.partial(self._stop_with_runtime, t) for t in running)
        wakes = (t.stop.set for t in running)  # if an interrupt cut its cancel short
        run_each(itertools.chain(stops, cancels, wakes), interrupt)

    def _stop_with_runtime(self, t: _Task) -> None:
        """Cancel *t* as the runtime ends; one still pending ends now, not when
        its gate lets it."""
        if not self._end_pending([t]):
            t.stop_with_runtime()

    def _tasks_ended(self, end_by: float) -> bool:
        """Wait until *end_by* for every task, those of the tree a task held
        on its way out included, to end or be lost; False if one still runs.
        The caller's own task, if any, is not waited for, nor are the spawner
        and its workers, ended after them (_stop_system())."""
        while True:
            with self._lock:
                # One ended, or lost, still found is in a tree that disagrees
                # with the tasks (_check_tree()): never waited for again
                walked = self._others()
                running = [t for t in walked if not t.ended and not _in_task(t)]
            if not running:
                return True
            self._cancel_strays(running)
            for t in running:
                if not self._ended_by(t, end_by):
                    return False

    def _cancel_strays(self, running: list[_Task]) -> None:
        """Cancel those of *running* no cancel reached: a tree that misses
        one hides it from the runtime's cancel, which only the walk's table
        finds (_check_tree() raises once the runtime is closed)."""
        default = self._stop_policy
        cancel = Reach.of(self._end_policy or default, default)
        strays = [t for t in running if t.cancelled is None]
        run_each(functools.partial(self._cancel_below, t, cancel) for t in strays)

    def _ended_by(self, t: _Task, end_by: float) -> bool:
        """Wait until *end_by* for *t*'s end. One still running STAGE_TIMEOUT
        after rt-io's timer would have lost it, its deadline and kill_timeout
        on, is lost here: that timer is gone, as on rt-io's death."""
        backstop = t.deadline + self._kill_timeout(t) + STAGE_TIMEOUT
        if _joined(t, min(end_by, backstop), self._ends_within):
            return True
        if time.monotonic() < backstop:  # end_by came first
            return False
        t.hard_stop()
        if not t.call_off():
            self._lose(t)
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
        self._check_tree()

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
            system = [t for t in self._system.tasks.values() if not t.ended]
        if not system:
            return True
        end_by = time.monotonic() + timeout
        # Killed in time for that to end it within the stage
        policy = Flat(timeout * (1 - KILL_SHARE), kill_timeout=timeout * KILL_SHARE)
        cancel = Reach.of(policy, self._stop_policy)
        self._stop_each(self._cancelled_below_node(self._system, cancel))
        late = [t for t in system if not _joined(t, end_by, self._ends_within)]
        for t in late:
            t.hard_stop()
            self._lose(t)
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
        *cancel*, then log the failure."""
        if cancel:
            try:
                if self._begin_end(self._stop_policy):
                    self._cancel_tree(self._stop_policy)
                    with self._lock:  # and those a tree that disagrees misses
                        walked = self._others()
                    self._cancel_strays(walked)
            finally:  # also before start() marked the runtime started: no task
                self._wake_join()
        self._lg.error(
            "runtime failed", extra={"io_thread": thread, "exception": cause}
        )

    def _not_running(self) -> NotRunningError:
        """What spawn() raises on a runtime not running; under the lock."""
        if self._failure is None:
            return NotRunningError("runtime is not running")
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


def stop_policy(config: Config) -> Reduced:
    """*config*'s stop_timeout, stop_share and kill_timeout, as Reduced: what
    a cancel() without a timeout is given."""
    return Reduced(
        config.stop_timeout, share=config.stop_share, kill_timeout=config.kill_timeout
    )


class Marked(NamedTuple):
    """The tasks a cancel or kill marked, still to be told, and the interrupt
    that came meanwhile: run_each() raises it once they are."""

    tasks: list[_Task]
    interrupt: BaseException | None


def run_each(
    steps: Iterable[Callable[[], object]], interrupt: BaseException | None = None
) -> None:
    """Call each of *steps*; *interrupt*, which came before, or else the first
    one a step raises is raised once all have been called."""
    for step in steps:
        try:
            step()
        except BaseException as e:
            interrupt = interrupt or e
    if interrupt is not None:
        try:
            raise interrupt
        finally:
            del interrupt  # its traceback holds this frame
