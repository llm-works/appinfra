# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runner: a service's state in the service Runtime."""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Protocol

from ...runtime import Chan, ChanClosedError, Task
from ..base import AsyncService, ScheduledService, Service
from ..errors import InvalidTransitionError
from ..state import TRANSITIONS, RestartPolicy, State, StateHook

# The policy of every runner given none; RestartPolicy is frozen, so one serves all
_DEFAULT_POLICY = RestartPolicy()

# Where a run's teardown() stands; none is owed before the first run
OWED, TEARING, TORN = 0, 1, 2

# A run's result when it did not end by itself: it was told to stop, or raised
UNSET: Any = object()


@dataclass(frozen=True, slots=True)
class Returned:
    """A service's end, as end_of() gives it: what its last run returned.
    Wrapped, as an error given stands for itself: a run may return an
    exception as its value."""

    value: Any


class _Ends(Protocol):
    """The runtime that admitted a runner, as the runner asks it for its end."""

    def ask_end(self, runner: Runner) -> Chan[Any]:
        """A channel the answer comes on: the channel closed once *runner* has
        left, or None if it has left already."""
        ...

    def end_of(self, runner: Runner) -> object:
        """How *runner* ended, once it has left: Returned or an error."""
        ...


def _check_service(service: object) -> Service:
    """Check that *service* is a Service, not both scheduled and async, and,
    if scheduled, keeps its tick loop.

    Returns:
        *service*, typed as a Service.

    Raises:
        TypeError: If it is not, is both a ScheduledService and an AsyncService,
            or is a ScheduledService overriding run(), its tick loop, which an
            override would replace.
    """
    if not isinstance(service, Service):
        raise TypeError(f"service must be a Service, got {type(service)}")
    if isinstance(service, ScheduledService) and isinstance(service, AsyncService):
        raise TypeError(
            f"service '{service.name}' is both a ScheduledService and an AsyncService"
        )
    if isinstance(service, ScheduledService) and (
        type(service).run is not ScheduledService.run
    ):
        raise TypeError(
            f"scheduled service '{service.name}' overrides run(), its tick loop: "
            "override tick() instead, and setup() or teardown() for what goes "
            "around the loop"
        )
    return service


class Runner:
    """A service in the service Runtime: its state, restart policy and the hooks
    observing its transitions, and the runtime task of its current step.

    A runner is a record. The Runtime's own task moves it, one message at a
    time, so it holds no lock; spawn() returns it to be read. Its hooks run on
    that task: a hook observes, and cannot call the Runtime back.
    """

    __slots__ = (
        "service",
        "name",
        "policy",
        "_state",
        "_hooks",
        "_retries",
        "_task",
        "_err",
        "_err_tb",
        "_result",
        "_teardown",
        "_owner",
        "_parent",
        "_children",
        "__weakref__",
    )

    def __init__(self, service: object, policy: RestartPolicy | None = None) -> None:
        """A runner of *service*, CREATED.

        Raises:
            TypeError: If *service* is not a Service (see _check_service()).
        """
        self.service: Service = _check_service(service)
        # Read once: the Runtime keys the service by it for its lifetime
        self.name: str = self.service.name
        self.policy = policy or _DEFAULT_POLICY
        self._state = State.CREATED
        # Created by the first on_state_change(): most runners have no hooks
        self._hooks: list[StateHook] | None = None
        self._retries = 0
        self._task: Task | None = None  # the current step: setup or run
        self._err: BaseException | None = None  # set through _error
        self._err_tb: TracebackType | None = None
        self._result: Any = UNSET  # what the last run returned, if it ended by itself
        self._teardown = TORN
        # The runtime task that admitted it, which alone moves it; set there
        self._owner: _Ends | None = None
        # The service whose run spawned it, and those its own run spawned and
        # that are still in the runtime, in start order; set by that task.
        # Created by the first child: most services have none
        self._parent: Runner | None = None
        self._children: list[Runner] | None = None

    @property
    def state(self) -> State:
        """Current state."""
        return self._state

    @property
    def retries(self) -> int:
        """Restart attempts since the service last became healthy."""
        return self._retries

    @property
    def can_restart(self) -> bool:
        """True if the restart policy still allows another restart attempt."""
        return (
            self.policy.restart_on_failure and self._retries < self.policy.max_retries
        )

    @property
    def restart_delay(self) -> float:
        """Seconds the restart policy waits before the next restart attempt."""
        return min(
            self.policy.backoff * (self.policy.backoff_multiplier**self._retries),
            self.policy.max_backoff,
        )

    @property
    def exception(self) -> BaseException | None:
        """What the service's last run raised, or why it did not run (a failed
        dependency, a child that failed it), if anything."""
        return self._err

    @property
    def _error(self) -> BaseException | None:
        """The error exception gives; the runtime's task sets it."""
        return self._err

    @_error.setter
    def _error(self, error: BaseException | None) -> None:
        # Its traceback as recorded, the run's own frames: each result() raises
        # the error from it, as raising the one object again would add every
        # earlier caller's frames to it
        self._err = error
        self._err_tb = None if error is None else error.__traceback__

    def result(self, timeout: float | None = None) -> Any:
        """Wait up to *timeout* seconds until the service has left the runtime
        for good, then return what its last run returned. Called in a run, the
        wait ends with StoppedError once that run is told to stop.

        Raises:
            Exception: What the service failed with (its run's error, a
                SetupError, ChildFailedError, ...), if it failed.
            StoppedError: If it was stopped; also as above.
            TimeoutError: If it has not left in time.
            RuntimeError: If it was never spawned, or from a state hook.
        """
        owner = self._admitted()
        # One deadline for both waits: the runtime's answer, then the end
        deadline = _deadline(timeout)
        left: Chan[None] | None = owner.ask_end(self).recv(timeout=_rest(deadline))
        if left is not None:
            # Nothing is sent on it: the wait ends as it closes, or times out
            with contextlib.suppress(ChanClosedError):
                left.recv(timeout=_rest(deadline))
        return self._ended(owner.end_of(self))

    async def aresult(self, timeout: float | None = None) -> Any:
        """result(), awaited on the event loop.

        Raises:
            As result().
        """
        owner = self._admitted()
        deadline = _deadline(timeout)
        reply = owner.ask_end(self)
        left: Chan[None] | None = await reply.arecv(timeout=_rest(deadline))
        if left is not None:
            with contextlib.suppress(ChanClosedError):
                await left.arecv(timeout=_rest(deadline))
        return self._ended(owner.end_of(self))

    def _ended(self, outcome: object) -> Any:
        """What the service's end says, as _ended() raises it; its recorded
        error from the traceback recorded with it."""
        error = self._err
        if error is not None and outcome is error:
            error.with_traceback(self._err_tb)
        return _ended(outcome)

    def _admitted(self) -> _Ends:
        """The runtime that admitted the service, which result() asks.

        Raises:
            RuntimeError: If it was never spawned.
        """
        owner = self._owner
        if owner is None:
            raise RuntimeError(f"service '{self.name}' was never spawned")
        return owner

    @property
    def task(self) -> Task | None:
        """The runtime task of the service's current step, its setup() or its
        run(); None between steps. A restart replaces it, so read it when
        needed rather than once. Its kind says what the service runs as, and
        an isolated one's task.process gives its child."""
        return self._task

    @property
    def parent(self) -> Runner | None:
        """The runner of the service whose run spawned this one
        (Service.spawn()), its service ``parent.service``; None for one the
        runtime itself was given (Runtime.spawn())."""
        return self._parent

    @property
    def children(self) -> tuple[Runner, ...]:
        """The services this one's current run spawned that are still in the
        runtime, in start order."""
        return tuple(self._children or ())

    def _stop_span(self, timeout: float) -> float:
        """How long a stop that gives the run *timeout* seconds can take: an
        isolated run's includes the forcing of its process."""
        task = self._task
        process = None if task is None else task.process
        return timeout if process is None else timeout + process.grace

    def _tree_span(self, timeout: float) -> float:
        """How long a stop of this service and its children can take: they
        stop one at a time, each given *timeout* seconds."""
        children = list(self._children or ())
        return self._stop_span(timeout) + sum(c._tree_span(timeout) for c in children)

    def is_alive(self) -> bool:
        """True while a step of the service runs: its setup, run or teardown.
        A teardown runs as a task of its own, beside the run or after it."""
        task = self._task
        return (task is not None and task.alive()) or self._teardown == TEARING

    def on_state_change(self, hook: StateHook) -> None:
        """Register a callback for state changes; register it before the
        service starts, as one added later may miss transitions.

        Args:
            hook: Callable(service_name, from_state, to_state).
        """
        if self._hooks is None:
            self._hooks = []
        self._hooks.append(hook)

    def _move(self, to: State) -> State:
        """Move to *to* and run the hooks; a failing hook is logged.

        Returns:
            The state moved from.

        Raises:
            InvalidTransitionError: If TRANSITIONS has no move from the current
                state to *to*.
        """
        old = self._state
        if to not in TRANSITIONS.get(old, set()):
            raise InvalidTransitionError(self.name, old, to)
        self._state = to
        for hook in self._hooks or ():
            try:
                hook(self.name, old, to)
            except Exception as e:
                self.service.lg.warning(
                    "state hook failed", extra={"exception": e, "hook": hook}
                )
        return old


def _deadline(timeout: float | None) -> float | None:
    """When a wait of *timeout* seconds from now ends (time.monotonic()); None
    for no limit."""
    return None if timeout is None else time.monotonic() + timeout


def _rest(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, none below 0; None for no limit."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _ended(outcome: object) -> Any:
    """What a service's end says: the value returned, or its error raised."""
    if isinstance(outcome, Returned):
        return outcome.value
    assert isinstance(outcome, BaseException), "end_of() gives one of the two"
    try:
        raise outcome
    finally:
        # Its traceback holds this frame: holding it in turn, the frame would
        # keep it and the caller's frames in a cycle
        del outcome
