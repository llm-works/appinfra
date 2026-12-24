# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""ScopeCancel: a cancel at a scope that decides when each of its tasks is
told."""

from __future__ import annotations

import functools
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Container, Iterable
from typing import Any

from ...chan.io import Timer
from ..ends import _noop
from ..task import Task
from .node import Branch
from .reach import Reach, due_at
from .steps import Step, run_each
from .timeout import TimeoutContext
from .tree import Tree


class ScopeCancel:
    """A cancel of a scope, as Scope.on_cancel() is given it. A task held in
    there is told by tell(), or once all those held below it have ended; all
    others as it returns.

    Holding a task gives it no more time: one not told once its timeout has
    passed is told then, and killed. What is still held as the task that owns
    the scope, or the nearest around it that has one, ends is told at once.
    """

    def __init__(self, scope: Branch[Any], at: Reach, tree: Tree) -> None:
        """The cancel *at* the tasks of *scope*, held by *tree*."""
        self._scope, self._at, self._tree = scope, at, tree
        self._lock = threading.Lock()  # guards everything below
        self._holding = True  # on_cancel() runs
        # Every task held, an owner before what is below it, and those told in
        # on_cancel(), which are once it has returned
        self._held: dict[Task, TimeoutContext] = {}
        self._early: list[Task] = []
        # Those each is held below, and how many held below each still run
        self._above: dict[Task, tuple[Task, ...]] = {}
        self._waits: Counter[Task] = Counter()
        # Those held and not told yet, each with the timer that tells it at
        # the latest; None until on_cancel() has returned
        self._untold: dict[Task, Timer | None] | None = None
        # Unregisters _tell_all() from the owner's end; let go with the last told
        self._forget_owner: Callable[[], None] = _noop

    def hold(self, task: Task, *, below: Iterable[Task] = ()) -> None:
        """Leave *task* running until tell(), or until all those held below it
        have ended. It is to end before the tasks *below*, held before it: its
        time is that of a level below them, as if each owned it. In
        on_cancel() only.

        Raises:
            ValueError: If *task* is none of the scope's own or held already,
                or one of *below* is not held.
            RuntimeError: Once on_cancel() has returned.
        """
        above = tuple(below)
        with self._lock:
            if not self._holding:
                raise RuntimeError("hold() is for on_cancel(): it has returned")
            if task._t.held_by is not self._scope:
                raise ValueError(f"{task!r} is not one of the scope's own tasks")
            if task in self._held:
                raise ValueError(f"{task!r} is held already")
            for other in above:
                if other not in self._held:
                    raise ValueError(f"{other!r}, given as below=, is not held")
            owners = [self._held[other] for other in above]
            at = Reach.beneath(*owners) if owners else self._at
            self._held[task] = at.context(task._t)
            if above:
                self._above[task] = above
                self._waits.update(above)

    def tell(self, task: Task) -> None:
        """Cancel *task*, held till now, and what it owns; from any thread.
        Nothing for one told already, or never held."""
        with self._lock:
            if self._untold is None:
                self._early.append(task)
                return
            if task not in self._untold:
                return
            timer, forget = self._untold.pop(task), _noop
            if not self._untold:
                forget, self._forget_owner = self._forget_owner, _noop
        if timer is not None:
            timer.cancel()
        forget()
        task._cancel_as(self._held[task])

    def _carry_out(
        self,
        on_cancel: Callable[[ScopeCancel], object],
        cancel_others: Callable[[Container[int]], object],
    ) -> None:
        """Have *on_cancel* hold what it will, then cancel the other tasks:
        *cancel_others*, given the ids of those held. One that fails holds
        none, and stops no cancel; an interrupt is raised once all is done."""
        interrupt = self._ask(on_cancel)
        held = [(task._t, ctx) for task, ctx in self._held.items()]
        interrupt = self._tree.give(held, interrupt)
        steps: list[Step] = [
            functools.partial(cancel_others, {task.id for task in self._held}),
            self._release,
        ]
        run_each(steps, interrupt)

    def _ask(self, on_cancel: Callable[[ScopeCancel], object]) -> BaseException | None:
        """Call *on_cancel*; returns the interrupt it raised, if any."""
        failed: BaseException | None = None
        try:
            on_cancel(self)
        except BaseException as e:
            failed = e
        with self._lock:
            self._holding = False
            if failed is not None:
                self._held.clear()
                self._above.clear()
        if isinstance(failed, Exception):
            self._tree.log_failed("on_cancel failed", failed)
            return None
        return failed

    def _release(self) -> None:
        """Let tell() tell: those told in on_cancel() now, each other one once
        all below it have ended, and at the latest at its deadline, or as it or
        the scope's owner ends."""
        now, timers = time.monotonic(), {}
        for task, ctx in self._held.items():
            due = due_at(ctx, now)
            tell = functools.partial(self.tell, task)
            timers[task] = None if due == math.inf else self._tree.call_at(due, tell)
        with self._lock:
            self._untold, early = timers, self._early
        for task in self._held:
            self._tree.once_ended(task._t, functools.partial(self._ended, task))
        run_each(functools.partial(self.tell, task) for task in early)
        owner: Any = self._scope._nearest_owned()._owner_task()
        if owner is not None and self._untold:
            forget = self._tree.once_ended(owner, self._tell_all)
            with self._lock:
                if self._untold:  # else the last was told meanwhile
                    self._forget_owner, forget = forget, _noop
            forget()

    def _ended(self, task: Task) -> None:
        """rt-io: *task* has ended; tell it, for what it left in its scopes,
        and those that no other is held below."""
        above = self._above.get(task, ())
        with self._lock:
            self._waits.subtract(above)
            ready = [other for other in above if not self._waits[other]]
        run_each(functools.partial(self.tell, other) for other in (task, *ready))

    def _tell_all(self) -> None:
        """Tell every task still held."""
        with self._lock:
            untold = list(self._untold or ())
        run_each(functools.partial(self.tell, task) for task in untold)
