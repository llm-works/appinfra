# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Stopping: a service's stop, its children's before it (one at a time or all
at once), the deadlines a stop gives up on, and stop() of the whole runtime."""

from __future__ import annotations

import functools
import time
from collections.abc import Callable

from ....runtime import TaskDone
from ...base import AsyncService, ScheduledService
from ...errors import ChildFailedError
from ...state import State
from ..runner import OWED, TEARING, Runner
from .base import Base, _Drain
from .common import _back_off, _in_setup, _reply


class Stopping(Base):
    """The stops of services, their children and the runtime."""

    def _on_deadline(self, runner: Runner, m: TaskDone) -> None:
        """A service stop() waited on did not end in time: go on without it."""
        sd = self._shutdown
        if sd is None or sd.deadline is None or sd.deadline.id != m.task_id:
            return
        if sd.current is runner:
            sd.current = None
            self._give_up(runner, sd.timeout)
            self._walk_shutdown()

    def _on_overdue(self, runner: Runner, m: TaskDone) -> None:
        """A child its parent's drain waited on did not end in time: the
        drain goes on without it."""
        parent = runner._parent
        drain = None if parent is None else self._draining.get(parent)
        if drain is None or drain.deadline is None or drain.deadline.id != m.task_id:
            return
        drain.deadline = None
        self._give_up(runner, drain.timeout)

    def _give_up(self, runner: Runner, timeout: float | None) -> None:
        """*runner* did not stop within *timeout*: logged, and no stop waits on
        it any longer; it leaves when its run or teardown ends, if ever. A
        parent's drain waiting on it goes on with the next child."""
        self._lg.warning(
            "service did not stop in time",
            extra={"service": runner.name, "timeout": timeout},
        )
        self._overdue.add(runner)
        parent = runner._parent
        drain = None if parent is None else self._draining.get(parent)
        if parent is not None and drain is not None and drain.current in (None, runner):
            drain.current = None
            self._drain_next(parent, drain)

    def _halt(self, runner: Runner, timeout: float) -> None:
        """Begin to stop *runner*, its run given *timeout* seconds before it is
        forced; its stops are answered once it has settled. Its children are
        stopped first, one at a time, last started first, each given
        *timeout*: it stops once they have left, and is not restarted."""
        if self._halts_children(runner, timeout):
            return
        if self._deps.is_waiting(runner.name):
            self._refuse(runner)
        elif _in_setup(runner):
            self._stop_asked.add(runner)  # stopped once its setup ends
        elif runner.state in (State.STARTING, State.RUNNING, State.IDLE):
            runner._move(State.STOPPING)
            self._end_run(runner, timeout)
        elif runner.name in self._backoffs:
            # Its end, cancelled or already queued, finds the stop asked
            # (_on_backoff()): stopped by its parent, it has no _stops entry
            self._stop_asked.add(runner)
            self._backoffs[runner.name].cancel()
        elif runner._teardown == TEARING:
            # A setup that ended expired or with a dependency down, being torn
            # down: stopped once its teardown settles
            self._stop_asked.add(runner)
        elif runner.state == State.STOPPING:
            # Stopping already, maybe under a longer timeout: this stop forces
            # an isolated run within its own. Nothing more for one on the loop
            # or a thread: cancelling an async run again would interrupt its
            # cleanup, and its token is stopped already
            task = runner._task
            if task is not None and task.process is not None:
                task.stop(timeout)
        else:
            self._let_go(runner)

    def _halts_children(self, runner: Runner, timeout: float) -> bool:
        """A stop of *runner* with children waits for them: stop them first,
        one at a time (_halt() again once they have left). A stop while they
        leave already ends its restart, and stops them within its own timeout
        too (_stop_again()).

        Returns:
            True if the stop waits for children.
        """
        drain = self._draining.get(runner)
        if drain is not None:
            self._stop_asked.add(runner)
            self._stop_again(runner, drain, timeout)
            return True
        if not self._live_children(runner):
            return False
        self._stop_asked.add(runner)
        self._children_first(
            runner, functools.partial(self._halt, runner, timeout), timeout
        )
        return True

    def _stop_again(self, runner: Runner, drain: _Drain, timeout: float) -> None:
        """Another stop of *runner* while its children leave: as a stop of a
        service already stopping, it forces within its own *timeout*. One at
        a time, the rest, and *runner* after them, get the shorter of the two
        timeouts, and the child stopping is stopped again with it; all at
        once, each child is stopped again with it."""
        if drain.timeout is None:
            for child in list(runner._children or ()):
                self._halt(child, timeout)
            return
        if timeout < drain.timeout:
            drain.timeout = timeout
            drain.then = functools.partial(self._halt, runner, timeout)
        if drain.current is not None:
            self._drain_halt(runner, drain, drain.current)

    def _end_run(self, runner: Runner, timeout: float) -> None:
        """Stop *runner*'s run: its token, and its task, which a process task
        must end within *timeout* seconds before the runtime forces it; on a
        stop, a failed health check and a ready() given up on alike.

        A plain service's run() on a thread may block elsewhere than on its
        token, and its teardown can release it: that teardown runs now. An
        async run is cancelled, a scheduled one ticks on its token, and an
        isolated one ends with its process: theirs follows the run. Its
        children leave first, all at once: a stop of the runtime's has stopped
        them already (_halt()), and a failed start ends them here."""
        then = functools.partial(self._end_run, runner, timeout)
        if self._children_first(runner, then):
            return
        runner.service.stopping.stop()
        if runner._task is not None:
            runner._task.stop(timeout)
        tears = runner not in self._isolated and not isinstance(
            runner.service, (ScheduledService, AsyncService)
        )
        if tears and runner._teardown == OWED:
            self._tear(runner)

    def _walk_shutdown(self) -> None:
        """Stop the next service of stop()'s queue, until one has to be waited
        for; reply to stop() once the queue is done."""
        sd = self._shutdown
        if sd is None:
            return
        sd.walking = True
        while sd.current is None and sd.queue:
            runner = sd.queue.pop(0)
            if self._runners.get(runner.name) is not runner:
                continue
            sd.current = runner
            self._stops.setdefault(runner, [])
            self._halt(runner, sd.timeout)
            if sd.current is runner:
                span = runner._tree_span(sd.timeout)
                sd.deadline = self._step(runner, "deadline", _back_off, span)
        sd.walking = False
        if sd.current is None and not sd.queue:
            self._shutdown = None
            _reply(sd.reply, None)

    def _shutdown_settled(self, runner: Runner) -> None:
        """*runner* settled: stop() goes on with the next service."""
        sd = self._shutdown
        if sd is None or sd.current is not runner:
            return
        sd.current = None
        if sd.deadline is not None:
            sd.deadline.cancel()
            sd.deadline = None
        if not sd.walking:
            self._walk_shutdown()

    # -- a parent's children ----------------------------------------------------------

    def _children_first(
        self, runner: Runner, then: Callable[[], None], timeout: float | None = None
    ) -> bool:
        """Stop *runner*'s children before *then*: one at a time, last started
        first, each given *timeout* seconds, if given; else all at once, each
        given its policy's stop_timeout, replacing a drain one at a time under
        way. *then* runs once the last of them has left the runtime.

        Returns:
            True if *then* waits for children; False if it has none.
        """
        live = self._live_children(runner)
        if not live:
            return False
        drain = _Drain(then, timeout)
        self._draining[runner] = drain
        if timeout is None:
            for child in live:
                self._halt(child, child.policy.stop_timeout)
        else:
            self._drain_next(runner, drain)
        return True

    def _live_children(self, runner: Runner) -> list[Runner]:
        """*runner*'s children that a stop of it still waits on: all but the
        overdue."""
        return [c for c in runner._children or () if c not in self._overdue]

    def _drain_halt(self, parent: Runner, drain: _Drain, child: Runner) -> None:
        """Stop *child*, the one *parent*'s drain stops now, within the drain's
        timeout; given up on if it has not left by the end of its span. A
        stop of the child already stopping keeps its deadline unless its own
        would end sooner: a later one would hold back the rest."""
        assert drain.timeout is not None, "one at a time"
        again = drain.current is child
        if not again and drain.deadline is not None:  # another child's
            drain.deadline.cancel()
            drain.deadline = None
        drain.current = child
        self._halt(child, drain.timeout)
        # Unless it left already, and the drain went on (_child_left())
        if drain.current is not child or self._draining.get(parent) is not drain:
            return
        span = child._tree_span(drain.timeout)
        due = time.monotonic() + span
        if drain.deadline is not None:
            if due >= drain.due:
                return
            drain.deadline.cancel()
        drain.deadline = self._step(child, "overdue", _back_off, span)
        drain.due = due

    def _drain_next(self, parent: Runner, drain: _Drain) -> None:
        """Go on with *parent*'s drain: one at a time, stop the next child
        once none is stopping; once none is left to wait on, run its then.

        A loop, not recursion: a child refused as it is halted (it waits for
        a dependency) leaves within that halt, and calls back here; the call
        returns, and the loop stops the next."""
        if drain.walking:
            return
        drain.walking = True
        try:
            while True:
                live = self._live_children(parent)
                if not live:
                    del self._draining[parent]
                    break
                if drain.timeout is None or drain.current is not None:
                    return
                self._drain_halt(parent, drain, live[-1])
        finally:
            drain.walking = False
        drain.then()

    def _child_left(self, parent: Runner, child: Runner) -> None:
        """*child* of *parent* left the runtime: a drain stopping them one at
        a time stops the next; one with none left goes on. A parent held for
        its overdue children settles once the last has left."""
        if parent in self._held:
            if not parent._children:
                self._held.discard(parent)
                self._settle(parent)
            return
        drain = self._draining.get(parent)
        if drain is None:
            return
        if child is drain.current:
            drain.current = None
            if drain.deadline is not None:
                drain.deadline.cancel()
                drain.deadline = None
        self._drain_next(parent, drain)

    def _child_failed(self, parent: Runner, child: Runner) -> None:
        """*child* left the runtime FAILED, for good: no restart left, or its
        start failed. Fail its parent's run with ChildFailedError, and the
        parent's policy decides, unless that run is ending already: stopped,
        failed by another child first, or the runtime stopping."""
        live = parent.state in (State.STARTING, State.RUNNING, State.IDLE)
        ending = parent in self._draining or parent.service.stopping.is_set()
        if self._closing or not live or ending:
            return
        self._lg.warning(
            "service failed: a child failed",
            extra={"service": parent.name, "child": child.name},
        )
        parent._error = ChildFailedError(parent.name, child.name, child._error)
        self._end_run(parent, parent.policy.stop_timeout)
