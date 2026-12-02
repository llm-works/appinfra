# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runner: a service's state in the service Runtime."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from types import TracebackType
from typing import Any

from ..runtime import StoppedError, StopToken, Task
from ..runtime.current import _current_token
from .base import AsyncService, ScheduledService, Service
from .errors import InvalidTransitionError, RunError, SetupError
from .state import TRANSITIONS, State, StateHook

# States in which a service has started and is, or was, healthy
UP = (State.RUNNING, State.IDLE, State.DONE)

# A run's result when it did not end by itself: it was told to stop, or raised
UNSET: Any = object()


class Condition(threading.Condition):
    """A Condition whose waits can also be awaited on an event loop, holding
    no thread: notify_all() wakes them as it wakes the threads waiting. The
    runtime's, one for all its runners; every wake goes through notify_all()."""

    def __init__(self) -> None:
        super().__init__()
        self._awaited: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    def notify_all(self) -> None:
        """Wake every wait, threads' and loops' alike. Called with the lock held."""
        super().notify_all()
        awaited, self._awaited = self._awaited, []
        for loop, woken in awaited:
            with contextlib.suppress(RuntimeError):  # its loop has closed
                loop.call_soon_threadsafe(_wake, woken)

    async def await_for(
        self, done: Callable[[], bool], token: StopToken | None = None
    ) -> bool:
        """Await until *done*(), checked under the lock, which the loop's thread
        holds only to check; False if *token* is stopped first. Cancelled, it
        leaves nothing behind."""
        loop = asyncio.get_running_loop()
        while True:
            with self:
                if done():
                    return True
                if token is not None and token.is_set():
                    return False
                woken: asyncio.Future[None] = loop.create_future()
                self._awaited.append((loop, woken))
            try:
                await woken
            except asyncio.CancelledError:
                with self, contextlib.suppress(ValueError):  # woken already
                    self._awaited.remove((loop, woken))
                raise


def _wake(woken: asyncio.Future[None]) -> None:
    """On its loop: resolve *woken*, unless its await was cancelled."""
    if not woken.done():
        woken.set_result(None)


# The condition of a runner no runtime admitted yet: its runtime's replaces it
_UNADMITTED = Condition()


class Runner:
    """A service in the service Runtime: its state, the hooks told of its
    transitions, and the runtime task it runs on.

    The service's own task moves it through its lifecycle; a stop moves it to
    STOPPING. Its hooks run on the thread making the transition.
    """

    __slots__ = (
        "service",
        "name",
        "_state",
        "_cond",
        "_hooks",
        "_task",
        "_token",
        "_err",
        "_err_tb",
        "_result",
        "_ended",
        "_abandoned",
        "_stop_asked",
        "_runtime",
        "_parent",
        "_children",
        "_waiting_on",
        "__weakref__",
    )

    def __init__(self, service: object) -> None:
        """A runner of *service*, CREATED.

        Raises:
            TypeError: If *service* is not a Service (see _check_service()).
        """
        self.service: Service = _check_service(service)
        self.name: str = self.service.name
        self._state = State.CREATED
        # Its runtime's, once admitted: one for every service, as waits are
        # few, and a lock of each would cost every idle service its size
        self._cond = _UNADMITTED
        # Created by the first on_state_change(): most runners have no hooks
        self._hooks: list[StateHook] | None = None
        self._task: Task | None = None
        # Its run's token, as service.stopping at its admission: a later run
        # of the same service has a token of its own
        self._token: StopToken | None = None
        self._err: BaseException | None = None
        self._err_tb: TracebackType | None = None  # _err's, as it ended
        self._result: Any = UNSET
        self._ended = False  # out of the runtime, its state final
        self._abandoned = False  # still running as its runtime stopped
        self._stop_asked = False  # stopped from outside: not to be restarted
        self._runtime: object | None = None  # the Runtime that admitted it
        self._parent: Runner | None = None
        # Created by the first child: most services have none
        self._children: list[Runner] | None = None
        self._waiting_on: str | None = None  # a dependency not running yet

    @property
    def state(self) -> State:
        """Current state."""
        return self._state

    @property
    def exception(self) -> BaseException | None:
        """What the service's run raised, or why it did not run, if anything."""
        return self._err

    @property
    def task(self) -> Task | None:
        """The runtime task the service runs on: a thread, the event loop, or
        a process (task.process); set by spawn(), for an isolated service
        once its process starts, and None once it has left."""
        return self._task

    @property
    def parent(self) -> Runner | None:
        """The runner of the service whose run spawned this one; None for one
        the runtime itself was given."""
        return self._parent

    @property
    def children(self) -> tuple[Runner, ...]:
        """The services this one's run spawned still in the runtime, in spawn
        order."""
        return tuple(self._children or ())

    def is_alive(self) -> bool:
        """True until the service has ended and left the runtime."""
        return not self._ended

    def on_state_change(self, hook: StateHook) -> None:
        """Call *hook*(name, old, new) on each transition, on the thread making
        it; register it before the service starts to see them all. A hook
        that raises is logged."""
        if self._hooks is None:
            self._hooks = []
        self._hooks.append(hook)

    def result(self, timeout: float | None = None) -> Any:
        """Wait up to *timeout* seconds until the service has left the runtime,
        then return what its run returned. Called in a run, the wait ends with
        StoppedError once that run is told to stop.

        Raises:
            Exception: What the service failed with, if it failed.
            StoppedError: If it was stopped; also as above.
            TimeoutError: If it has not left in time.
            RuntimeError: If it was never spawned.
        """
        token = self._result_token()
        wake = None if token is None else token._on_stop(self._notify)
        try:
            gone = self._wait(self._gone, timeout, token)
        finally:
            if wake is not None:
                wake()
        if not gone:
            raise TimeoutError(f"service '{self.name}' has not ended")
        return self._outcome()

    async def aresult(self, timeout: float | None = None) -> Any:
        """result(), awaited on the event loop: the wait holds no thread, and
        a cancelled one leaves nothing behind.

        Raises:
            As result().
        """
        token = self._result_token()
        wake = None if token is None else token._on_stop(self._notify)
        try:
            async with asyncio.timeout(timeout):
                gone = await self._cond.await_for(self._gone, token)
        except TimeoutError:
            raise TimeoutError(f"service '{self.name}' has not ended") from None
        finally:
            if wake is not None:
                wake()
        if not gone:
            raise StoppedError()
        return self._outcome()

    def _result_token(self) -> StopToken | None:
        """The token of the task a wait for the result runs in, which ends it.

        Raises:
            RuntimeError: If the service was never spawned.
        """
        if self._runtime is None:
            raise RuntimeError(f"service '{self.name}' was never spawned")
        return _current_token()

    def _gone(self) -> bool:
        """True once the service has left, or was left behind."""
        return self._ended or self._abandoned

    # -- the runtime's side ---------------------------------------------------------

    def _wait(
        self,
        done: Callable[[], bool],
        timeout: float | None,
        token: StopToken | None = None,
    ) -> bool:
        """Wait until *done*(), at most *timeout* seconds.

        Raises:
            StoppedError: If *token* is stopped first.
        """
        with self._cond:
            met = self._cond.wait_for(
                lambda: done() or (token is not None and token.is_set()), timeout
            )
            if met and not done():
                raise StoppedError()
        return met

    def _left(self) -> bool:
        """True once the service has ended and left the runtime."""
        return self._ended

    def _notify(self) -> None:
        """Wake the waits on the runner, to look again."""
        with self._cond:
            self._cond.notify_all()

    def _move(self, to: State) -> None:
        """Move to *to*, then run the hooks.

        Raises:
            InvalidTransitionError: If TRANSITIONS has no move to *to*.
        """
        old = self._set(to, final=False)
        if to != old:
            self._tell(old, to)

    def _set(self, to: State, *, final: bool) -> State:
        """Set the state to *to*, *final* marking the service gone, and wake
        the waits on it; the hooks are the caller's to run.

        Returns:
            The state moved from.

        Raises:
            InvalidTransitionError: If TRANSITIONS has no move to *to*.
        """
        with self._cond:
            old = self._state
            if to != old and to not in TRANSITIONS.get(old, set()):
                raise InvalidTransitionError(self.name, old, to)
            self._state = to
            if final and self._err is not None:
                # Each result() raises it from here: raising the one object
                # again would add every earlier caller's frames to it
                self._err_tb = self._err.__traceback__
            self._ended = self._ended or final
            self._cond.notify_all()
        return old

    def _move_if(self, olds: tuple[State, ...], to: State) -> bool:
        """Move to *to* if the state is one of *olds*, checked and made under
        the lock.

        Returns:
            True if moved.
        """
        with self._cond:
            old = self._state
            if old not in olds:
                return False
            self._state = to
            self._cond.notify_all()  # its runtime's: dependency waits too
        self._tell(old, to)
        return True

    def _tell(self, old: State, new: State) -> None:
        """Run the hooks on a move from *old* to *new*; a failing one is
        logged."""
        for hook in self._hooks or ():
            try:
                hook(self.name, old, new)
            except Exception as e:
                self.service.lg.warning(
                    "state hook failed", extra={"exception": e, "hook": hook}
                )

    def _outcome(self) -> Any:
        """What result() gives once the service has left, or was left behind."""
        if self._state == State.DONE:
            return None if self._result is UNSET else self._result
        if self._state == State.STOPPED:
            raise StoppedError(f"service '{self.name}' was stopped")
        if self._state == State.FAILED and self._err is not None:
            raise self._err.with_traceback(self._err_tb)
        if self._state == State.FAILED:
            raise self._startup_error()
        raise RunError(self.name, "the runtime stopped before it ended")

    def _startup_error(self) -> BaseException:
        """Why the service, no longer starting, did not come up."""
        error = self._err
        if isinstance(error, (SetupError, RunError)):
            return error
        if self._state != State.FAILED:
            return RunError(self.name, "stopped during startup")
        if error is None:
            return RunError(self.name, "exited during startup")
        failure = RunError(self.name, f"exited during startup: {error}")
        failure.__cause__ = error
        return failure


def _check_service(service: object) -> Service:
    """Check that *service* is a Service, not both scheduled and async, and,
    if scheduled, keeps its tick loop.

    Raises:
        TypeError: If it is not, is both, or is a ScheduledService overriding
            run(), its tick loop.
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
