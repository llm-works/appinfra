# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the holder of a spawned service asks the manager through."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, final

from ..runtime import Chan, NotRunningError, Promise, Task
from .facts import Facts, state_of
from .messages import Op, aask, ask, refuse_on_a_loop
from .state import State, Verdict


@final
class Handle:
    """A spawned service, as Services.spawn() or Service.spawn() returns it.

    The ``a``-prefixed methods are the same, awaited on an event loop.
    """

    __slots__ = ("_facts", "_home", "_inbox", "_task", "name")
    _facts: Facts  # what healthy(), result(), stop() and state read and wait on
    # In the process the facts were made in, the manager's: they are read
    # here. A copy in another process has the manager work the state out
    _home: bool
    _inbox: Chan[Any]
    _task: Task | None  # set by the run that spawned it: stopped from there
    name: str

    def __init__(self) -> None:
        """Refused with TypeError: a Handle comes from spawn()."""
        raise TypeError("a Handle comes from spawn()")

    @classmethod
    def _of(
        cls, inbox: Chan[Any], facts: Facts, task: Task | None, home: bool
    ) -> Handle:
        """The handle of the run *facts* are of; for the spawn() of Services
        and of a run."""
        self = object.__new__(cls)
        self._inbox, self._facts, self.name = inbox, facts, facts.name
        self._task, self._home = task, home
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickled as it crosses to another process: a copy is not home."""
        return (Handle._of, (self._inbox, self._facts, self._task, False))

    @property
    def state(self) -> State:
        """The service's state: the one it left in, once it has.

        Raises:
            NotRunningError: If the services closed with it still running.
        """
        if self._home:
            return state_of(self._facts)
        refuse_on_a_loop("state")
        state: State | None = None
        with contextlib.suppress(NotRunningError):  # closed: `over` is settled
            state = ask(self._inbox, Op.LOOK, self._facts.key)
        return state if state is not None else self._facts.over.wait().state

    async def astate(self) -> State:
        """state, awaited: a child's handle asks the manager for it."""
        if self._home:
            return state_of(self._facts)
        state: State | None = None
        with contextlib.suppress(NotRunningError):
            state = await aask(self._inbox, Op.LOOK, self._facts.key)
        return state if state is not None else (await self._facts.over).state

    def result(self, timeout: float | None = None) -> Any:
        """Wait until the service has left; return what its run returned, or raise
        what it failed with (StoppedError if it was stopped). Read after the
        services have closed too.

        Raises:
            TimeoutError: If it has not left by *timeout*.
            NotRunningError: If the services closed with it still running.
        """
        check_timeout(timeout)
        try:
            verdict = self._facts.over.wait(timeout)
        except TimeoutError:
            raise self._not_ended() from None
        return verdict.outcome()

    def _not_ended(self) -> TimeoutError:
        """Why a wait for the service's end ran out."""
        return TimeoutError(f"service '{self.name}' has not ended")

    def stop(self, timeout: float | None = None) -> None:
        """Stop the service; return once it has left.

        Raises:
            TimeoutError: If it has not left by *timeout*; it is killed then,
                and one on a thread is ABANDONED.
        """
        check_timeout(timeout)
        refuse_on_a_loop("stop")  # before anything is stopped
        if self._task is not None:
            self._task.cancel()
        with contextlib.suppress(NotRunningError):  # closed: `over` is settled
            ask(self._inbox, Op.STOP, self._facts.key)
        with contextlib.suppress(TimeoutError):
            self._facts.over.wait(timeout)
            return
        if ask(self._inbox, Op.GIVE_UP, self._facts.key):  # unless it left meanwhile
            raise self._given_up(timeout)

    def _given_up(self, timeout: float | None) -> TimeoutError:
        """Why a stop() ran out, the manager having given up on the service;
        a child's task is killed here: it is its spawning run's, which the
        manager cannot reach."""
        if self._task is not None:
            self._task.kill()
        return TimeoutError(f"service '{self.name}' did not stop in {timeout}s")

    def healthy(self, timeout: float | None = None) -> State:
        """Wait until the service has come up; return its state.

        Raises:
            DependencyNotRunningError: If it still waits for a dependency at *timeout*.
            NotStartedError: If its spawner has not run its task by *timeout*.
            HealthTimeoutError: If it is not healthy by *timeout*.
            SetupError: If its setup() failed.
            RunError: If it failed or was stopped while starting.
        """
        check_timeout(timeout)
        try:
            verdict = self._facts.healthy.wait(timeout)
        except TimeoutError:
            verdict = None
        if verdict is None:  # asked outside the handler: no TimeoutError chained
            refuse_on_a_loop("healthy")
            why = ask(self._inbox, Op.LATE, self._facts.key, timeout)
            if why is not None:
                raise why
            verdict = self._facts.healthy.wait()  # it settled meanwhile
        verdict.outcome()
        return verdict.state

    async def aresult(self, timeout: float | None = None) -> Any:
        """result(), awaited."""
        check_timeout(timeout)
        try:
            verdict = await awaited(self._facts.over, timeout)
        except TimeoutError:
            raise self._not_ended() from None
        return verdict.outcome()

    async def astop(self, timeout: float | None = None) -> None:
        """stop(), awaited."""
        check_timeout(timeout)
        if self._task is not None:
            self._task.cancel()
        with contextlib.suppress(NotRunningError):
            await aask(self._inbox, Op.STOP, self._facts.key)
        with contextlib.suppress(TimeoutError):
            await awaited(self._facts.over, timeout)
            return
        if await aask(self._inbox, Op.GIVE_UP, self._facts.key):
            raise self._given_up(timeout)

    async def ahealthy(self, timeout: float | None = None) -> State:
        """healthy(), awaited."""
        check_timeout(timeout)
        try:
            verdict = await awaited(self._facts.healthy, timeout)
        except TimeoutError:
            verdict = None
        if verdict is None:
            why = await aask(self._inbox, Op.LATE, self._facts.key, timeout)
            if why is not None:
                raise why
            verdict = await self._facts.healthy  # it settled meanwhile
        verdict.outcome()
        return verdict.state


async def awaited(promise: Promise[Verdict], timeout: float | None) -> Verdict:
    """*promise*'s value, awaited up to *timeout* seconds; TimeoutError past it."""
    if timeout is None:
        return await promise
    if timeout == 0:
        # asyncio.wait_for(…, 0) may give up before its first step: read at
        # once where that is allowed, which a copy from another process is not
        try:
            return promise.wait(0)
        except NotRunningError:  # a RuntimeError too: the services are closed
            raise
        except RuntimeError:
            pass
    return await asyncio.wait_for(promise, timeout)


def check_timeout(timeout: float | None) -> None:
    """Refuse a negative *timeout*, before anything is asked."""
    if timeout is not None and timeout < 0:
        raise ValueError(f"timeout must not be negative, got {timeout}")
