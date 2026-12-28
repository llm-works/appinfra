# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tree: a runtime's tasks, and every cancel and kill of them."""

from __future__ import annotations

import functools
import itertools
import threading
import time
from collections.abc import Callable, Container, Iterable, Set
from typing import Any

from ....log import Logger
from ...chan.io import Timer
from ...config import Config
from ..ending import Ending
from ..kind import TaskKind
from ..task import _Task
from .deadlines import Deadlines, Entry
from .node import (
    Branch,
    Found,
    Member,
    Node,
    Passing,
    find,
    find_from,
    find_joined,
    was_reached,
    without,
)
from .node import add as add_under
from .node import remove as remove_under
from .reach import Reach, due_at, give_times, set_heights
from .steps import Marked, Step, run_each
from .timeout import FlatTimeout, ReducedTimeout, TimeoutContext, TimeoutPolicy

# rt-io's call_at(): None before the runtime has an rt-io; once that has
# ended, a Timer that never fires
CallAt = Callable[[float, Callable[[], None]], Timer | None]

# The steps for a scope's tasks the tree does not hold, given the ids of
# those it reached
Rest = Callable[[Set[int]], Iterable[Step]]


def stop_policy(config: Config) -> ReducedTimeout:
    """*config*'s stop_timeout, stop_share and kill_timeout, as ReducedTimeout: what
    a cancel() without a timeout is given."""
    return ReducedTimeout(
        config.stop_timeout, share=config.stop_share, kill_timeout=config.kill_timeout
    )


class Tree:
    """The tasks of a runtime still running, by id and by what owns each, and
    their stops: a cancel reaches what a task owns a level down, each task
    with the time its policy gives it, and kills what overruns that.

    The runtime's lock guards it. What says so is called with it held, the
    rest without it: check() and lost_by() read without it, all others take
    it, and run no caller's policy and no task's stop under it.
    """

    # Set, under the lock, by a walk that found the tree and the table apart
    _disagreed = False

    def __init__(
        self,
        lg: Logger,
        lock: threading.Lock,
        config: Config,
        ending: Ending,
        call_at: CallAt,
        end_pending: Callable[[_Task], bool],
    ) -> None:
        """*lock* is the runtime's; *end_pending* ends a task still pending,
        without its call, and returns False for any other."""
        self._lg, self._lock, self._ending = lg, lock, ending
        self._call_at, self._end_pending = call_at, end_pending
        self._kill_timeout = config.kill_timeout
        # What a cancel() without a timeout is given
        self.default = stop_policy(config)
        # The tasks still running, by id; a task keeps its own outcome
        self._tasks: dict[int, _Task] = {}
        self._node: Node[_Task] = Node(None)  # the same tasks as a tree
        # Those of them that run the others, in a tree apart: stopped after
        # all others (stop_last())
        self._last: Node[_Task] = Node(None)
        # When a cancelled task still running is killed
        self._deadlines = Deadlines()

    # -- the tasks: with the lock held ---------------------------------------

    def get(self, task_id: int) -> _Task | None:
        """The task *task_id*, if it still runs; with the lock held."""
        return self._tasks.get(task_id)

    def runs(self, t: Member) -> bool:
        """True while *t* is among the tasks; with the lock held."""
        return self._tasks.get(t.id) is t

    def claim(self, scope: Branch[Any]) -> None:
        """Bind *scope* to this tree, before its first task is made; with the
        lock held. RuntimeError if it is another's."""
        node = scope._node
        if node.tree is None:
            node.tree = self
        elif node.tree is not self:
            raise RuntimeError("the scope belongs to another runtime")

    def takes(self, scope: Branch[Any] | None) -> bool:
        """Whether a task owns *scope*, or the nearest scope around it that one
        does, and no cancel has reached that task yet: the cancel under way
        then finds what joins the scope. Or whether another process has the
        cancel, and tells the scope's tasks. With the lock held."""
        while scope is not None:
            owner = scope._owner_task()
            if owner is not None:
                held = self.runs(owner) or owner.held_in is not None
                return held and not was_reached(owner)
            if scope._told_there():
                return True
            scope = scope._outer()
        return False

    def untold(self, scope: Branch[Any] | None) -> bool:
        """Whether the tasks of *scope* are still to be told by a scope around
        them that passes a cancel on (Branch._passes_on()): no strays. Not
        once the task nearest around them was. Without the lock too."""
        while scope is not None and not scope._passes_on():
            owner: Any = scope._owner_task()
            if owner is not None and (was_reached(owner) or owner.stop.is_set()):
                return False
            scope = scope._outer()
        return scope is not None

    def add(self, t: _Task, scope: Branch[Any] | None, *, last: bool) -> None:
        """Take *t*, in *scope* if not None, or with *last* among those that
        stop_last() stops; with the lock held."""
        self._tasks[t.id] = t
        add_under(self._last if last else self._node, t, scope, self.runs)

    def drop(self, t: _Task) -> bool:
        """Take *t* out, as it ends; with the lock held. False if it was no
        longer there."""
        if not self.runs(t):  # a child's call has the id of its loop task
            return False
        del self._tasks[t.id]
        # Out of _tasks first: runs() then says an owner it leaves has ended
        remove_under(self._last if self._is_last(t) else self._node, t, t.held_by)
        return True

    def keep_last(self, which: Callable[[_Task], bool]) -> None:
        """Move the tasks in no scope that *which* picks to those stop_last()
        stops; with the lock held."""
        tasks = self._node.tasks
        for t in [t for t in tasks.values() if which(t)]:
            self._last.tasks[t.id] = tasks.pop(t.id)

    def last(self) -> list[_Task]:
        """The tasks stop_last() is to stop; with the lock held."""
        return [t for t in self._last.tasks.values() if not t.ended]

    def others(self) -> list[_Task]:
        """Every task but those stop_last() stops, those one held on its way
        out included; with the lock held."""
        return [t for t in self._walk() if not self._is_last(t)]

    def _is_last(self, t: _Task) -> bool:
        """Whether stop_last() stops *t*."""
        return t.id in self._last.tasks

    def _walk(self) -> list[_Task]:
        """Every task in the tree, each once, under the lock, then any of the
        table it misses: if the two disagree, check() raises once the sweep is
        done."""
        walked = self._node.walk() + self._last.walk()
        seen = set(walked)
        if len(seen) == len(walked) == len(self._tasks) and all(
            self._tasks.get(t.id) is t for t in walked
        ):
            return walked
        self._disagreed = True
        once = list(dict.fromkeys(walked))  # in walk order, each once
        return once + [t for t in self._tasks.values() if t not in seen]

    def check(self) -> None:
        """Log, then AssertionError, if a walk found the tree and the table to
        disagree: a bug in keeping them, raised once a sweep is done."""
        if self._disagreed:  # logged off the lock, and under python -O too
            self._lg.error("the tree and the runtime's tasks disagreed")
        assert not self._disagreed, "the tree and the runtime's tasks disagreed"

    # -- cancel --------------------------------------------------------------

    def cancel(self, t: _Task, cancel: Reach | TimeoutContext) -> None:
        """Cancel *t* and every task of the scopes it owns, a level down each,
        also once *t* has ended; one still running at its deadline is killed."""
        if t.scopes:
            self._cancel_with(t, cancel)
        else:
            self._cancel_one(t, cancel)

    def cancel_scope(
        self, scope: Branch[Any], cancel: Reach, rest: Rest, but: Container[int] = ()
    ) -> None:
        """Cancel every task beneath *scope*, its own as *cancel* itself, as a
        scope is no level, except its running ones of the ids *but* and what
        those own; then take the steps *rest* gives."""

        def walk(passing: Passing) -> Found[_Task]:
            return find(
                [without(scope._node, but) if but else scope._node], cancel, passing
            )

        self._tell(self._cancel, self._marked(walk), rest)

    def close(self, scope: Branch[Any], cancel: Reach) -> None:
        """Have *scope* take no more tasks, *cancel* having come to it."""
        with self._lock:
            scope._node.cancelled = scope._node.cancelled or cancel

    # What a ScopeCancel (scope_cancel.py) needs for the tasks it holds

    def give(
        self,
        held: list[tuple[_Task, TimeoutContext]],
        interrupt: BaseException | None,
    ) -> BaseException | None:
        """Give each task *held* its time, an owner before what is below it,
        for cancels still to come; *interrupt* as for give_times()."""
        with self._lock:  # what each owns too, for its height alone
            found = [c for t, ctx in held for c in find_from(t, ctx).contexts]
        set_heights(found)
        return self._give_times([ctx for _, ctx in held], interrupt)

    def call_at(self, when: float, fn: Callable[[], None]) -> Timer | None:
        """Call *fn* on rt-io at *when*, as _Runtime._call_at()."""
        return self._call_at(when, fn)

    def once_ended(self, t: _Task, fn: Callable[[], None]) -> Callable[[], None]:
        """Call *fn* on rt-io as *t* ends; returns what unregisters it."""

        def ended() -> None:
            self._call_at(time.monotonic(), fn)

        return self._ending.at_end(t, ended)

    def log_failed(self, message: str, e: Exception) -> None:
        """Log that a caller's code failed with *e*, which stops no cancel."""
        self._lg.warning(message, extra={"exception": e})

    def cancel_strays(
        self, tasks: Iterable[_Task], policy: TimeoutPolicy | None
    ) -> None:
        """Cancel those of *tasks* no cancel reached, with *policy*, None for
        the default: a tree that misses one hides it from every other cancel."""
        cancel = Reach.of(policy or self.default, self.default)
        strays = [t for t in tasks if not was_reached(t)]
        run_each(functools.partial(self.cancel, t, cancel) for t in strays)

    def stop_all(self, policy: TimeoutPolicy, first: Step) -> None:
        """Cancel every task but those stop_last() stops as *policy* reaches
        each from the top: all marked, *first* called, then each told."""
        cancel = Reach.of(policy, self.default)
        marked = self._marked(lambda passing: find([self._node], cancel, passing))
        self._stop_each(marked, (first,))

    def stop_last(self, policy: TimeoutPolicy) -> None:
        """Cancel the tasks kept for the last, with *policy*."""
        cancel = Reach.of(policy, self.default)
        self._stop_each(
            self._marked(lambda passing: find([self._last], cancel, passing))
        )

    def stop_beneath(self, call: int, ctx: TimeoutContext) -> None:
        """In a child: cancel every task as its process task's cancel, *ctx*,
        reaches it (_beneath_call()); *call* is the id of that one's call."""
        self._stop_each(
            self._marked(lambda passing: self._beneath_call(call, ctx, passing))
        )

    def stop_unmarked(self) -> None:
        """In a child whose link has ended: cancel every task, as no cancel
        that gives any its time."""
        with self._lock:
            marked = Marked(self._walk(), None)
        self._stop_each(marked)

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
            # cancel as its task is spawned (Branch._cancelled_with())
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

    def _cancel_with(
        self,
        t: _Task,
        cancel: Reach | TimeoutContext,
        interrupt: BaseException | None = None,
    ) -> None:
        """Cancel *t* and what it owns, as _marked() marks them."""
        ctx = cancel if isinstance(cancel, TimeoutContext) else cancel.context(t)
        marked = self._marked(lambda passing: find_from(t, ctx, passing), interrupt)
        self._tell(self._cancel, marked)

    def _beneath_call(
        self, call: int, ctx: TimeoutContext, passing: Passing
    ) -> Found[_Task]:
        """Under the lock: the call, if held here, as *ctx*, whatever it runs
        as; every other task beneath it, a level down: those of its scopes and
        the rest of the tree alike."""
        t = self._tasks.get(call)
        rest = find([without(self._node, (call,))], Reach.beneath(ctx), passing)
        if t is None:
            return rest
        found = find_from(t, ctx, passing)
        return Found(found.tasks + rest.tasks, found.nodes + rest.nodes)

    def _cancel(self, t: _Task) -> None:
        """Set *t*'s stop and cancel its call. One still pending is
        discarded, without waiting for a slot."""
        if not self._end_pending(t):
            t.cancel()

    def _stop_each(self, marked: Marked, first: Iterable[Step] = ()) -> None:
        """Call *first*, mark each stop of the *marked* tasks, then cancel
        each, then set each stop: sending a cancel lets other threads run, and
        a task not begun by then must find its own stop set."""
        running, interrupt, pass_on = marked
        stops = [*first, *pass_on, *(t.stop._mark for t in running)]
        cancels = (functools.partial(self._stop_with_runtime, t) for t in running)
        wakes = (t.stop.set for t in running)  # if an interrupt cut its cancel short
        run_each(itertools.chain(stops, cancels, wakes), interrupt)

    def _stop_with_runtime(self, t: _Task) -> None:
        """Cancel *t* as the runtime ends; one still pending ends now, not when
        its gate lets it."""
        if not self._end_pending(t):
            t.stop_with_runtime()

    # -- kill ----------------------------------------------------------------

    def kill(self, t: _Task) -> None:
        """Kill *t* and every task of the scopes it owns."""
        ctx = self._kill_reach().context(t)
        self._tell(self._kill, self._killed(lambda: find_from(t, ctx)))

    def kill_scope(self, scope: Branch[Any], rest: Rest) -> None:
        """Kill every task beneath *scope*, then take the steps *rest* gives."""
        killed = self._killed(lambda: find([scope._node], self._kill_reach()))
        self._tell(self._kill, killed, rest)

    def kill_all(self, first: Step) -> None:
        """Kill every task, those kept for the last too: all marked, *first*
        called, then each killed."""
        nodes, reach = (self._node, self._last), self._kill_reach()
        killed = self._killed(lambda: find(nodes, reach))
        kills = (functools.partial(self._kill, t) for t in killed.tasks)
        run_each(itertools.chain([first], kills), killed.interrupt)

    def give_up(self, t: _Task) -> None:
        """Hard-stop *t* and lose it now, whatever time it has left; one whose
        call has not begun ends as stopped."""
        t.hard_stop()
        if not t.call_off():
            self.lose(t)

    def lose(self, t: _Task) -> None:
        """Declare *t*, still running after its hard stop, lost (Ending.lose()).
        A worker whose process is still being created leaves nothing running,
        as its kill comes once it is: no warning."""
        starting = self._is_last(t) and t.kind is TaskKind.PROCESS
        starting = starting and t.process_detail().pid is None
        self._ending.lose(t, warn=not starting)

    def lost_by(self, t: _Task) -> float:
        """When *t*, still running, is lost: its deadline, and the seconds it
        then has to end after its hard stop; math.inf with no deadline."""
        return t.deadline + self._to_end_killed(t)

    def _to_end_killed(self, t: _Task) -> float:
        """Seconds *t* has to end after its hard stop: those of the cancel
        whose deadline it has, else the config's."""
        by = t.deadline_by
        given = None if by is None else by[1].kill_timeout
        return self._kill_timeout if given is None else given

    def _kill_reach(self) -> Reach:
        """A kill, as it marks what it reaches: a cancel with no time left."""
        return Reach.of(FlatTimeout(0.0, kill_timeout=self._kill_timeout), self.default)

    def _killed(self, walk: Callable[[], Found[_Task]]) -> Marked:
        """The tasks *walk*, called under the lock, finds, for the caller to
        kill: each marked, as a cancel marks it."""
        with self._lock:
            found = walk()
            # The kill's own FlatTimeout: no one's code
            interrupt = self._give_times(found.contexts)
            return Marked(self._mark(found), interrupt)

    def _kill(self, t: _Task) -> None:
        """Hard-stop *t*. One still running its kill_timeout (_to_end_killed())
        later is lost; a thread, which nothing ends, at once; one of another
        process, there. One still pending is discarded, without waiting for a
        slot; one whose call has not begun ends as stopped."""
        if self._end_pending(t):
            return
        t.hard_stop()
        if t.lost_elsewhere or t.call_off():
            return
        if t.lost_at_kill():
            self.lose(t)
        else:  # once rt-io has stopped, join() loses it
            with self._lock:  # its backstop (lost_by()); no timer, no overrun
                t.deadline = min(t.deadline, time.monotonic())
            self._unless_ended(
                t, self._to_end_killed(t), functools.partial(self.lose, t)
            )

    def _unless_ended(self, t: _Task, delay: float, fn: Callable[[], None]) -> None:
        """Call *fn* on rt-io *delay* seconds on, unless *t* has ended by then.
        Dropped once rt-io has stopped."""
        timer = self._call_at(time.monotonic() + delay, fn)
        if timer is None:
            return

        def forget() -> None:
            timer.cancel()

        self._ending.at_end(t, forget)

    # -- marks and deadlines -------------------------------------------------

    def _tell(
        self, step: Callable[[_Task], None], marked: Marked, rest: Rest | None = None
    ) -> None:
        """Take *step* for each of the *marked* tasks, then the steps *rest*
        gives; the interrupt is raised once all are taken."""
        steps: list[Step] = [*marked.pass_on]
        steps += [functools.partial(step, t) for t in marked.tasks]
        if rest is not None:
            steps += rest({t.id for t in marked.tasks})
        run_each(steps, marked.interrupt)

    def _marked(
        self,
        walk: Callable[[Passing], Found[_Task]],
        interrupt: BaseException | None = None,
    ) -> Marked:
        """The tasks *walk*, called under the lock, finds, for the caller to
        cancel: each marked, and to be killed if it still runs at its deadline.
        Marked once their policy has given them their time, asked off the lock
        as it is anyone's code; then so is what joined meanwhile."""
        marked: list[_Task] = []
        passing: Passing = {}
        with self._lock:
            found = walk(passing)
        while found.nodes or found.tasks:
            contexts = found.contexts
            if passing:
                set_heights(self._beneath(passing))
            set_heights(contexts)
            interrupt = self._give_times(contexts, interrupt)
            with self._lock:
                marked += self._mark(found)
                arm = self._set_deadlines(found.tasks)
                # Only those: a spawn after this finds the cancel, as marked
                found = find_joined(found, passing)
            self._arm(arm)
        pass_on = [functools.partial(s._pass_on, at) for s, at in passing.items()]
        return Marked(marked, interrupt, pass_on)

    def _beneath(self, passing: Passing) -> list[TimeoutContext]:
        """What is beneath the scopes *passing* a cancel on, for the heights of
        their owners."""
        with self._lock:
            found = [find([scope._node], at) for scope, at in passing.items()]
        return [ctx for each in found for ctx in each.contexts]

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
        # The tasks first: a scope reads its mark without the lock, and refuses
        # a spawn for it, which a task here may end with or wait for
        for task, ctx in found.tasks:
            task.cancelled = task.cancelled or ctx
        # The first kept: a task that joins a reached scope later is
        # cancelled with it
        for node, at in found.nodes:
            if node.cancelled is None:
                node.cancelled = at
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

    def _arm(self, at: float | None) -> None:
        """Arm rt-io's timer for the deadline *at*, unless None. Once rt-io has
        ended it never fires: join() kills."""
        if at is not None:
            self._call_at(at, self._overran)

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
