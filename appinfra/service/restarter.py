# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Restarter: keeps one service running, spawning it again after it fails,
as a RestartPolicy says. The runtime itself restarts nothing."""

from __future__ import annotations

import functools
import threading
from typing import Any

from ..runtime import StoppedError, StopToken, this_task
from .base import Service
from .runner import Runner
from .runtime import Runtime, _Children
from .state import RestartPolicy, State, StateHook

# The states of a run that had come up before it failed
_RAN = (State.RUNNING, State.IDLE)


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

    @property
    def runner(self) -> Runner | None:
        """The latest runner of the service; None before spawn()."""
        return self._runner

    def wait(self, timeout: float | None = None) -> Any:
        """Wait until the service has ended with no restart to follow, and
        return what its last run returned (Runner.result()).

        Raises:
            TimeoutError: If it has not in time.
            StoppedError: If a stop called off the restart that was to follow.
            As Runner.result() of the last runner.
        """
        if not self._done.wait(timeout):
            raise TimeoutError("the service has not ended for good")
        if self._called_off:
            raise StoppedError("its restart was called off by a stop")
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
        watch = functools.partial(self._on_state, service, isolate, hooks)
        runner = self._rt._spawn(service, isolate, self._parent, None, (*hooks, watch))
        self._runner = runner
        return runner

    def stop_restarts(self) -> None:
        """Restart no more: a restart waiting out its backoff is not made. The
        service itself runs on; Runtime.stop_service() stops it."""
        self._token.stop()

    def _on_state(
        self,
        service: Service,
        isolate: bool,
        hooks: tuple[StateHook, ...],
        _name: str,
        old: State,
        new: State,
    ) -> None:
        """The hook on each runner: RUNNING starts the count over; an end
        with no restart to follow is the end; a failure restarts."""
        if new == State.RUNNING:
            self._attempts = None
        elif new in (State.DONE, State.STOPPED):
            self._done.set()
        elif new == State.FAILED and not self._restarts(old):
            self._attempts = None
            self._done.set()
        elif new == State.FAILED:
            self._restart(service, isolate, hooks)

    def _restarts(self, old: State) -> bool:
        """True if a failure from *old* is restarted: it ran, or an attempt
        failed, the policy allows another, and no stop was asked of it."""
        if not self._policy.restart_on_failure or self._token.is_set():
            return False
        if self._runner is not None and self._runner._stop_asked:
            return False
        if self._attempts is None and old not in _RAN:
            return False  # its first start failed
        return (self._attempts or 0) < self._policy.max_retries

    def _restart(
        self, service: Service, isolate: bool, hooks: tuple[StateHook, ...]
    ) -> None:
        """Spawn *service* again once its backoff has passed."""
        attempts = self._attempts or 0
        self._attempts = attempts + 1
        self._rt._tasks.spawn(
            self._later,
            service,
            isolate,
            hooks,
            self._delay(attempts),
            name=f"{service.name}/restart",
            token=self._token,
        )

    def _later(
        self,
        service: Service,
        isolate: bool,
        hooks: tuple[StateHook, ...],
        delay: float,
    ) -> None:
        """Wait out the backoff, then spawn again, unless stopped first."""
        if this_task().token.wait(delay):
            self._call_off()
            return
        try:
            self.spawn(service, isolate=isolate, hooks=hooks)
        except (RuntimeError, StoppedError):  # the runtime or the run stopping
            self._call_off()

    def _call_off(self) -> None:
        """A stop came before the restart: none follows."""
        self._called_off = True
        self._done.set()

    def _delay(self, attempts: int) -> float:
        """Seconds before the attempt after *attempts* others."""
        policy = self._policy
        try:
            delay = policy.backoff * policy.backoff_multiplier**attempts
        except OverflowError:  # far past the cap, many attempts allowed
            return policy.max_backoff
        return min(delay, policy.max_backoff)
