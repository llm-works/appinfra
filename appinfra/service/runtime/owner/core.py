# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Owner: the service Runtime's own task, which reads the inbox that
requests and the ends of the services' tasks reach, and hands each to the part
that acts on it. Everything here runs on that one task, so it needs no lock."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from ....runtime import Chan, ChanClosedError, StoppedError, TaskDone, this_task
from ...base import _SPAWNER
from ...errors import DependencyNotRunningError, RunError
from ...state import State
from ..runner import Runner
from .admission import Admission
from .base import _Shutdown
from .common import UP, _end_of, _in_setup, _reply, _startup_error, _task_id
from .health import Health
from .lifecycle import Lifecycle
from .messages import Ended, GiveUp, Ready, Services, Spawn, Stop, StopService
from .restarts import Restarts
from .stopping import Stopping


class Owner(Lifecycle, Stopping, Restarts, Health, Admission):
    """The state of a service Runtime and the task that alone reads and writes
    it: serve() handles the inbox's messages one at a time, each request and
    each end of a service's step."""

    # -- asked from any thread --------------------------------------------------------

    def ask_end(self, runner: Runner) -> Chan[Any]:
        """A channel the answer comes on, at once: the channel closed once
        *runner* has left the runtime for good, or None if it has left already
        (end_of() then says how it ended). Asked of serve(); once it has
        ended, the answer is None.

        Raises:
            RuntimeError: On serve()'s own task (a state hook): it would wait
                for a close only it makes.
        """
        if self._task_id is not None and _task_id() == self._task_id:
            raise RuntimeError(
                f"result() of '{runner.name}' called from a state hook: hooks run "
                "on the runtime's own task, which answers it"
            )
        reply: Chan[Any] = Chan(1)
        try:
            self._inbox.send(Ended(runner, reply))
        except ChanClosedError:
            _reply(reply, None)
        return reply

    def end_of(self, runner: Runner) -> object:
        """How *runner* ended, once it has left or serve() has ended:
        Returned(value), or the error it failed or was stopped with."""
        return _end_of(runner)

    # -- read once serve() has ended ------------------------------------------------

    def services(self) -> dict[str, Runner]:
        """The services left in the runtime, by name: for after serve() ended."""
        return dict(self._runners)

    def take_failure(self, runner: Runner) -> BaseException | None:
        """Why *runner* did not start, if no ready() was told: for after
        serve() ended."""
        return self._failures.pop(runner, None)

    # -- the task -------------------------------------------------------------------

    def serve(self) -> None:
        """The runtime's own task: handle each message in turn until stop()
        closes the inbox. A failing handler is logged and its request gets the
        error; the next message is handled regardless. The spawn handle is
        set here, in this task's context, which each step's task copies."""
        _SPAWNER.set(self._spawner)
        self._task_id = this_task().id
        with contextlib.suppress(StoppedError):
            for message in self._inbox:
                try:
                    _HANDLERS[type(message)](self, message)
                except Exception as e:
                    self._lg.warning(
                        "runtime message failed",
                        extra={"message": type(message).__name__, "exception": e},
                    )
                    reply = getattr(message, "reply", None)
                    if reply is not None:
                        _reply(reply, e)
                    del reply
                # The next message can be long in coming: meanwhile this frame
                # holds nothing of this one, the runner a stop let go of least
                del message
        self._answer_ends()

    def _answer_ends(self) -> None:
        """serve() has ended: the result() calls still waiting are on services
        a stop gave up on, which will not leave through it. Their channels
        close, as every service's has for a call asked from now on."""
        for left in self._ends.values():
            left.close()
        self._ends.clear()

    # -- requests --------------------------------------------------------------------

    def _on_spawn(self, m: Spawn) -> None:
        runner = m.runner
        refusal = self._refusal(m)
        if refusal is not None:
            _reply(m.reply, refusal)
            return
        runner._owner = self
        if m.parent is not None:
            parent = self._runners[m.parent.name]  # _refusal(): it is this one
            runner._parent = parent
            if parent._children is None:
                parent._children = []
            parent._children.append(runner)
        # Only once accepted: a refused spawn of a running instance leaves the
        # token its run waits on in place
        runner.service.stopping = self._token_for(runner)
        self._runners[runner.name] = runner
        if m.isolate:
            self._isolated.add(runner)
        _reply(m.reply, None)
        if self._deps.all_run(runner.service):
            self._begin(runner)
        else:
            self._deps.wait(runner.service)
            self._watch_dependencies(runner.service)

    def _on_ready(self, m: Ready) -> None:
        runner = m.runner
        if self._refused_foreign(runner, m.reply):
            return
        failure = self._failures.pop(runner, None)
        if failure is not None:
            _reply(m.reply, failure)
        elif runner.state in UP:
            _reply(m.reply, None)
        elif self._runners.get(runner.name) is not runner:
            _reply(m.reply, _startup_error(runner))
        elif runner.state in (State.STOPPING, State.STOPPED):
            _reply(m.reply, RunError(runner.name, "stopped during startup"))
        else:
            self._ready.setdefault(runner, []).append(m.reply)
            self._watch(runner)

    def _on_ended(self, m: Ended) -> None:
        """A result(): None if the runner has left, else the channel closed
        once it does (_drop())."""
        runner = m.runner
        if self._runners.get(runner.name) is not runner:
            _reply(m.reply, None)
            return
        left = self._ends.get(runner)
        if left is None:
            left = self._ends[runner] = Chan(0)
        _reply(m.reply, left)

    def _on_give_up(self, m: GiveUp) -> None:
        """A ready() timed out: its wait is taken back, then name the missing
        dependency of a service still waiting, or end the start of one still
        in setup() or starting, which fails it."""
        runner, reply = m.runner, m.reply
        if self._refused_foreign(runner, reply):
            return
        waits = self._ready.get(runner)
        if waits is not None and m.waited in waits:
            waits.remove(m.waited)
            if not waits:
                del self._ready[runner]
        waiting = self._deps.is_waiting(runner.name)
        if waiting and self._runners.get(runner.name) is runner:
            missing = self._deps.missing(runner.service)
            _reply(reply, DependencyNotRunningError(runner.name, missing))
            return
        if runner.state == State.STARTING:
            self._end_run(runner, runner.policy.stop_timeout)
        elif _in_setup(runner):
            self._expired.add(runner)  # once set up, it fails (_on_setup())
        _reply(reply, None)

    def _refused_foreign(self, runner: Runner, reply: Chan[Any]) -> bool:
        """Refuse a runner this runtime did not admit: another runtime's, or
        one refused at spawn.

        Returns:
            True if refused, with ValueError replied.
        """
        if runner._owner is self:
            return False
        error = ValueError(
            f"{runner.name!r} is not a service of runtime {self._name!r}"
        )
        _reply(reply, error)
        return True

    def _on_stop_service(self, m: StopService) -> None:
        """stop_service(): answered twice, first with how long the stop can
        take, counted here, where children are admitted; then once the runner
        has settled. Once gone, only the second."""
        if self._runners.get(m.runner.name) is not m.runner:
            _reply(m.reply, None)
            return
        _reply(m.reply, m.runner._tree_span(m.timeout))
        self._stops.setdefault(m.runner, []).append(m.reply)
        self._halt(m.runner, m.timeout)

    def _on_stop(self, m: Stop) -> None:
        """stop(): refuse the waiting, end the backoffs, then stop the started
        services one at a time, last started first."""
        self._closing = True
        for name in self._deps.waiting():
            # Refusing one fails what waited on it: gone by its turn
            if self._deps.is_waiting(name):
                self._refuse(self._runners[name])
        for task in self._backoffs.values():
            task.cancel()
        # Only the started are left, last started first (_begin() keeps the
        # order): a child starts after its parent, a dependent after what it
        # depends on, so each stops first, whatever tree it is in
        queue = list(reversed(self._runners.values()))
        self._shutdown = _Shutdown(queue, m.timeout, m.reply)
        self._walk_shutdown()

    def _on_services(self, m: Services) -> None:
        _reply(m.reply, dict(self._runners))

    def _on_task_done(self, m: TaskDone) -> None:
        """A step's task ended: hand it to its step's handler."""
        name, _, step = (m.name or "").rpartition("/")
        runner = self._runners.get(name)
        if runner is not None:
            _STEPS[step](self, runner, m)


_HANDLERS: dict[type, Callable[[Owner, Any], None]] = {
    Spawn: Owner._on_spawn,
    Ready: Owner._on_ready,
    Ended: Owner._on_ended,
    GiveUp: Owner._on_give_up,
    StopService: Owner._on_stop_service,
    Stop: Owner._on_stop,
    Services: Owner._on_services,
    TaskDone: Owner._on_task_done,
}

_STEPS: dict[str, Callable[[Owner, Runner, TaskDone], None]] = {
    "setup": Owner._on_setup,
    "run": Owner._on_run,
    "teardown": Owner._on_teardown,
    "health": Owner._on_health,
    "backoff": Owner._on_backoff,
    "deadline": Owner._on_deadline,
    "overdue": Owner._on_overdue,
}
