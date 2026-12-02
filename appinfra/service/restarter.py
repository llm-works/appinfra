# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Restarter: keeps one service running, spawning it again after it fails,
as a RestartPolicy says. The runtime itself restarts nothing."""

from __future__ import annotations

import functools
import threading
from collections.abc import Callable
from typing import Any

from ..runtime import StoppedError, StopToken, this_task
from ..runtime.current import _current_token
from .base import Service
from .runner import Runner
from .runtime import Runtime, _Children
from .state import RestartPolicy, State, StateHook

# The states of a run that had come up before it failed
_RAN = (State.RUNNING, State.IDLE)


def _nothing() -> None:
    """No call-off registered."""


class Restarter:
    """Spawns a service, and spawns it again, as a new runner, each time it
    fails after it ran: after the policy's backoff, which grows with each
    attempt that fails in turn, up to max_retries; an attempt reaching
    RUNNING starts the count over. A failed first start is not restarted.

    Made on a Runtime, it spawns a service of the runtime; made in a run on
    its service, it spawns a child of that run, and the run's end calls off a
    restart still to come.

    Example:
        restarter = Restarter(rt, RestartPolicy(max_retries=5))
        restarter.spawn(Database(lg, cfg))
        ...
        restarter.stop_restarts()  # no restart from now on; the service runs on

        def run(self) -> None:  # in a service: its child, restarted
            Restarter(self, RestartPolicy()).spawn(Fetcher(self.lg, site))
    """

    def __init__(self, where: Runtime | Service, policy: RestartPolicy) -> None:
        """A restarter spawning into *where*, the runtime or the run of a
        service.

        Raises:
            RuntimeError: If *where* is a service not in a runtime here, as
                Service.spawn() raises.
        """
        if isinstance(where, Runtime):
            self._rt, self._parent, scope = where, None, where._root
        else:
            spawner = where._children_spawner()
            assert isinstance(spawner, _Children)
            self._rt, self._parent, scope = spawner._runtime, where, where.stopping
        self._policy = policy
        # Stopped by stop_restarts(), the runtime's stop, or the end of the run
        # spawned in:
        # no more restarts
        self._token: StopToken = scope.child()
        self._attempts: int | None = None  # in an episode: attempts made
        self._runner: Runner | None = None
        self._done = threading.Event()  # the service ended, no restart to follow
        self._called_off = False  # a stop ended a restart's backoff
        self._refused: Exception | None = None  # why the runtime refused a restart
        # Unregisters the call-off a stop makes while a restart waits its backoff
        self._backoff_off: Callable[[], None] = _nothing

    @property
    def runner(self) -> Runner | None:
        """The latest runner of the service; None before spawn()."""
        return self._runner

    @property
    def active(self) -> bool:
        """True from spawn() until the service has ended with no restart to
        follow: while it runs, and while a restart waits out its backoff."""
        return self._runner is not None and not self._done.is_set()

    def wait(self, timeout: float | None = None) -> Any:
        """Wait until the service has ended with no restart to follow, and
        return what its last run returned (Runner.result()).

        Raises:
            TimeoutError: If it has not in time.
            StoppedError: If a stop called off the restart that was to follow.
            Exception: What the runtime refused the restart that was to
                follow with (a name taken meanwhile: ValueError, ...).
            As Runner.result() of the last runner.
        """
        if not self._done.wait(timeout):
            raise TimeoutError("the service has not ended for good")
        if self._called_off:
            raise StoppedError("its restart was called off by a stop")
        if self._refused is not None:
            raise self._refused
        assert self._runner is not None, "done follows a spawn"
        return self._runner.result(0)

    def spawn(
        self,
        service: Service,
        *,
        isolate: bool = False,
        hooks: tuple[StateHook, ...] = (),
    ) -> Runner:
        """Spawn *service* where this restarter spawns, *hooks* on this runner
        and on each restart's.

        Raises:
            StoppedError: Once the restarter is stopped, or the run it spawns
                in has ended.
            As Runtime.spawn(), or as Service.spawn() in a run.
        """
        if self._token.is_set():
            raise StoppedError("the restarter is stopped")
        runner = Runner(service)
        for hook in hooks:
            runner.on_state_change(hook)
        runner.on_state_change(
            functools.partial(self._on_state, runner, service, isolate, hooks)
        )
        # Published before it can move: its hooks judge the current attempt
        previous, self._runner = self._runner, runner
        try:
            # The calling task's token, as Service.spawn() passes it: a task
            # left by an ended run spawns into no later run
            self._rt._run(runner, isolate, self._parent, _current_token())
        except BaseException:
            self._runner = previous  # refused: it never ran
            raise
        # A stop since the check above: the stop may have read the previous
        # runner, so this one is stopped here. One after this check reads
        # this runner, published already, and stops it itself. Called off
        # before the halt: the halted runner's end may finish supervision
        # first, and its outcome is the stop's, not the runner's
        if self._token.is_set():
            self._called_off = True
            self._rt._halt(runner, self._rt._tasks.config.stop_timeout)
            raise StoppedError("the restarter is stopped")
        return runner

    def stop_restarts(self) -> None:
        """Restart no more: a restart waiting out its backoff is not made. The
        service itself runs on; Runtime.stop_service() stops it."""
        self._token.stop()

    def _on_state(
        self,
        runner: Runner,
        service: Service,
        isolate: bool,
        hooks: tuple[StateHook, ...],
        _name: str,
        old: State,
        new: State,
    ) -> None:
        """The hook on each runner: RUNNING starts the count over; an end
        with no restart to follow is the end; a failure restarts. Only the
        current attempt's moves count: an earlier one's are past."""
        if runner is not self._runner:
            return
        if new == State.RUNNING:
            self._attempts = None
        elif new in (State.DONE, State.STOPPED):
            self._finish()
        elif new == State.FAILED and not self._restarts(old):
            self._attempts = None
            self._finish()
        elif new == State.FAILED:
            self._restart(service, isolate, hooks)

    def _restarts(self, old: State) -> bool:
        """True if a failure from *old* is restarted: it ran, or an attempt
        failed, the policy allows another, and no stop was asked of it."""
        if not self._policy.restart_on_failure or self._token.is_set():
            return False
        if self._runner is not None and self._runner._stop_asked:
            return False  # the current attempt's: _on_state checked it is
        if self._attempts is None and old not in _RAN:
            return False  # its first start failed
        return (self._attempts or 0) < self._policy.max_retries

    def _restart(
        self, service: Service, isolate: bool, hooks: tuple[StateHook, ...]
    ) -> None:
        """Spawn *service* again once its backoff has passed. A stop from now
        on calls the restart off, even one that keeps its task from starting:
        a task whose token is stopped before it begins is never called."""
        attempts = self._attempts or 0
        self._attempts = attempts + 1
        self._backoff_off = self._token._on_stop(self._call_off)
        try:
            self._rt._tasks.spawn(
                self._later,
                service,
                isolate,
                hooks,
                self._delay(attempts),
                name=f"{service.name}/restart",
                token=self._token,
            )
        except RuntimeError:  # the runtime's tasks are stopping
            self._call_off()

    def _later(
        self,
        service: Service,
        isolate: bool,
        hooks: tuple[StateHook, ...],
        delay: float,
    ) -> None:
        """Wait out the backoff, then spawn again, unless stopped first."""
        if this_task().token.wait(delay):
            return  # called off by the stop already
        self._backoff_off()  # the backoff is over: the spawn answers a stop
        try:
            self.spawn(service, isolate=isolate, hooks=hooks)
        except (RuntimeError, StoppedError):  # the runtime or the run stopping
            self._call_off()
        except Exception as e:  # refused: its name taken meanwhile, a cycle
            self._refused = e
            self._finish()

    def _call_off(self) -> None:
        """A stop came before the restart: none follows."""
        self._called_off = True
        self._finish()

    def _finish(self) -> None:
        """Supervision is over, no restart to follow: the token leaves the
        tree it was made in, which would keep it until that tree stops, and
        wait() returns. Every end comes through here."""
        self._token.detach()
        self._done.set()

    def _delay(self, attempts: int) -> float:
        """Seconds before the attempt after *attempts* others."""
        policy = self._policy
        try:
            delay = policy.backoff * policy.backoff_multiplier**attempts
        except OverflowError:  # far past the cap, many attempts allowed
            return policy.max_backoff
        return min(delay, policy.max_backoff)
