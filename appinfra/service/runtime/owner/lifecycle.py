# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle: its setup, its run (a task here, or a process of its
own when isolated), its teardown, and the state it settles in."""

from __future__ import annotations

import copy
import functools
from typing import Any

from ....log.mp import LogQueueListener
from ....runtime import StoppedError, Task, TaskDone, process_context
from ...errors import DependencyFailedError, RunError
from ...state import State
from .. import child as child_process
from ..runner import OWED, TEARING, TORN, UNSET, Runner
from .base import Base, _Child
from .common import (
    _current,
    _end_token,
    _overrides,
    _reply,
    _setup_error,
    _startup_error,
)


class Lifecycle(Base):
    """The steps of a service's start, run and end."""

    def _begin(self, runner: Runner) -> None:
        """Start *runner*: its setup step, or its launch if it has no setup()
        here (none of its own, or isolated: it sets up in its child)."""
        if runner.name not in self._restarting:  # a restart keeps its place
            self._runners[runner.name] = self._runners.pop(runner.name)
            siblings = None if runner._parent is None else runner._parent._children
            if siblings is not None:  # its parent's list too: in start order
                siblings.remove(runner)
                siblings.append(runner)
        if runner in self._isolated or not _overrides(runner.service, "setup"):
            self._launch(runner)
        else:
            runner._task = self._step(runner, "setup", runner.service.setup)

    def _on_setup(self, runner: Runner, m: TaskDone) -> None:
        if not _current(runner, m):
            return
        runner._task = None
        expired = runner in self._expired
        self._expired.discard(runner)
        # The start rule again, once set up: a dependency may have stopped,
        # left or failed during setup()
        down = self._deps.down(runner.service)
        if m.error is not None:
            self._setup_failed(runner, _setup_error(runner, m.error))
        elif runner in self._stop_asked or self._closing:
            # Set up, but stopped first: it never runs, and is torn down
            for state in (State.INITD, State.STARTING, State.STOPPING):
                runner._move(state)
            _end_token(runner)
            self._tear(runner)
        elif down is not None or expired:
            # Torn down first: it fails once settled (_ended())
            runner._error = (
                DependencyFailedError(runner.name, down)
                if down is not None
                else RunError(runner.name, "not ready in time")
            )
            _end_token(runner)
            self._tear(runner)
        else:
            self._launch(runner)

    def _setup_failed(self, runner: Runner, error: BaseException) -> None:
        """Setup failed: a restart attempt tries again or ends; a start fails.
        A stop asked during the setup ends it either way, and is answered."""
        self._lg.warning(
            "service failed to start",
            extra={"service": runner.name, "exception": error},
        )
        runner._error = error
        stopped = runner in self._stop_asked
        self._stop_asked.discard(runner)
        if runner.name in self._restarting and not stopped:
            _end_token(runner)  # this attempt's; the next one gets its own
            self._retry(runner)
            return
        if runner.state != State.FAILED:
            runner._move(State.FAILED)
        self._fail(runner, error)
        self._let_go(runner)

    def _let_go(self, runner: Runner) -> None:
        """*runner* will not run again: answer its stops, take it out of the
        runtime, and let stop() go on if it was stopping it."""
        stops = self._stops.pop(runner, ())
        self._forget(runner)
        for reply in stops:  # once gone, as in _ended()
            _reply(reply, None)
        self._shutdown_settled(runner)

    def _launch(self, runner: Runner) -> None:
        """Spawn *runner*'s run as a task: STARTING until healthy."""
        runner._move(State.INITD)
        runner._move(State.STARTING)
        runner._error = None
        try:
            self._start_run(runner)
        except Exception as e:  # the run never began: its start fails with e
            runner._error = e
            runner._teardown = TORN
            _end_token(runner)
            self._settle(runner)
            return
        awaited = runner in self._ready or self._deps.awaited(runner.name)
        if awaited or runner.name in self._restarting:
            self._watch(runner)

    def _start_run(self, runner: Runner) -> None:
        """Spawn *runner*'s run task."""
        service = runner.service
        if runner in self._isolated:
            runner._task = self._launch_child(runner)
            runner._teardown = OWED  # the parent's part: its log forwarding
        else:
            # On the loop for an AsyncService, else on a thread. Under the root
            # token, not service.stopping: a child would give that token a set
            # of children to hold. A stop reaches the run anyway: _end_run()
            # stops the token and cancels the task.
            runner._task = self._step(runner, "run", service.run)
            runner._teardown = OWED if _overrides(service, "teardown") else TORN

    def _launch_child(self, runner: Runner) -> Task:
        """Spawn an isolated service's run in a child process, its log records
        forwarded to the service's logger here. What it set up is undone if
        the spawn fails."""
        service = runner.service
        ctx = process_context()
        queue = ctx.Queue()
        child = _Child(ctx.Event(), LogQueueListener(queue, service.lg))
        child.listener.start()
        self._children[runner] = child
        try:
            return self._spawn_child(runner, child, queue)
        except BaseException:
            del self._children[runner]
            child.listener.stop()
            raise

    def _spawn_child(self, runner: Runner, child: _Child, queue: Any) -> Task:
        """The run task of an isolated service, given its log queue."""
        service = runner.service
        clone = copy.copy(service)  # a logger does not pickle; the child makes its own
        if hasattr(clone, "_lg"):
            clone._lg = None  # type: ignore[assignment]
        config = service.lg.queue_config(queue)
        return self._step(
            runner,
            "run",
            child_process.main,
            clone,
            child.healthy,
            config,
            process=True,  # under the root token, as _launch() says
        )

    def _on_run(self, runner: Runner, m: TaskDone) -> None:
        """The run ended: its token stops, the teardown runs if owed, and the
        state settles once torn down."""
        if not _current(runner, m):
            return
        runner._task = None
        # The run's error, unless the run was failed first: a child that
        # failed it, or its health check; what it raised then follows from that.
        # A StoppedError is no error of a run told to stop (its token is set
        # here, before _end_token()); from an unstopped run, it is another's
        failed = runner._error is not None  # _launch() clears it for each run
        told = runner.service.stopping.is_set()
        stopped = isinstance(m.error, StoppedError) and told
        if m.error is not None and not stopped and not failed:
            runner._error = m.error
        # A result only from a run that ended by itself: one told to stop, or
        # ended by a failed health check or a ready() given up on, has none
        ended_itself = m.error is None and not told
        runner._result = m.result if ended_itself else UNSET
        _end_token(runner)
        # A check blocked in is_healthy() outlives the run: what it reports
        # later is the ended run's, and the next start gets a check of its own
        self._health.pop(runner.name, None)
        # Its children are told to stop by its token; they leave before its
        # teardown, all at once, and it settles after them
        if not self._children_first(runner, functools.partial(self._run_ended, runner)):
            self._run_ended(runner)

    def _run_ended(self, runner: Runner) -> None:
        """The run has ended and its children have left: tear it down if owed,
        then settle."""
        if runner._teardown == OWED:
            self._tear(runner)
        elif runner._teardown == TORN:
            self._settle(runner)

    def _tear(self, runner: Runner) -> None:
        """Tear *runner*'s service down on a task, or settle at once if there
        is nothing to tear down."""
        child = self._children.pop(runner, None)
        if child is not None:
            task = self._step(runner, "teardown", child.listener.stop)
        elif _overrides(runner.service, "teardown"):
            task = self._step(runner, "teardown", runner.service.teardown)
        else:
            runner._teardown = TORN
            self._settle(runner)
            return
        runner._teardown = TEARING
        self._tearing[runner.name] = task.id

    def _on_teardown(self, runner: Runner, m: TaskDone) -> None:
        if self._tearing.get(runner.name) != m.task_id:
            return
        del self._tearing[runner.name]
        if m.error is not None:
            runner.service.lg.warning(
                "teardown failed", extra={"exception": m.error, "service": runner.name}
            )
        runner._teardown = TORN
        if runner._task is None:
            self._settle(runner)

    def _settle(self, runner: Runner) -> None:
        """Once the run has ended and been torn down: STOPPED after a stop, DONE
        after a clean end of a RUNNING service, FAILED after an error or any
        end of a start. A parent with overdue children still in the runtime
        waits for them (_child_left()): no child outlives its parent's stay."""
        if runner._children:
            self._held.add(runner)
            return
        old = runner.state
        to = {State.STOPPING: State.STOPPED, State.STARTING: State.FAILED}.get(old)
        if (
            old == State.STARTING
            and runner._error is None
            and runner._result is not UNSET
        ):
            to = State.DONE  # returned before its health check passed: a clean end
        elif old in (State.RUNNING, State.IDLE):
            to = State.DONE if runner._error is None else State.FAILED
        elif old == State.CREATED:  # set up, then its dependency left
            to = State.FAILED
        if to is not None:
            runner._move(to)
        self._ended(runner, old, to or old)

    def _ended(self, runner: Runner, old: State, new: State) -> None:
        """Act on a settled run: answer the waits, restart a failed service the
        policy allows, else take it out of the runtime."""
        if old in (State.STARTING, State.CREATED) and new != State.DONE:
            self._fail(runner, _startup_error(runner))
        # Answered once out of the runtime and its parent's children: what a
        # caller reads then shows it gone
        stops = self._stops.pop(runner, ())
        stopped = runner in self._stop_asked
        self._stop_asked.discard(runner)
        restart = (
            new == State.FAILED
            and not stopped
            and (old in (State.RUNNING, State.IDLE) or runner.name in self._restarting)
        )
        if restart and self._runners.get(runner.name) is runner:
            self._retry(runner)
        else:
            self._forget(runner)
        for reply in stops:
            _reply(reply, None)
        self._shutdown_settled(runner)
