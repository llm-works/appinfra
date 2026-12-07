# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services the service tests run: module level, so they pickle to a
Scheduler's workers, and reporting over process Chans."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from collections.abc import Callable, Coroutine
from typing import Any

from appinfra.log import Logger
from appinfra.runtime import Chan
from appinfra.service import AsyncService, ScheduledService, Service

# Seconds a wait expected to end now may take, a worker's start included
DUE = 30.0


class Probe(Service):
    """Returns *value*, or raises it if an exception; with *park*, once stopped.

    *torn* gets its name as it is torn down; *steps* gets "<name> <step>" for
    setup, run and teardown. *setup_waits*: its setup() waits for its stop.
    *setup_takes*: its setup() waits for a value there. *torn_waits*: its
    teardown() then waits for a value there.
    """

    def __init__(
        self,
        lg: Logger,
        name: str,
        *,
        value: Any = None,
        park: bool = False,
        deps: tuple[str, ...] = (),
        torn: Chan[str] | None = None,
        steps: Chan[str] | None = None,
        setup_error: BaseException | None = None,
        setup_waits: bool = False,
        setup_takes: Chan[Any] | None = None,
        teardown_error: BaseException | None = None,
        torn_waits: Chan[Any] | None = None,
    ) -> None:
        self._lg, self._name, self._value, self._park = lg, name, value, park
        self._deps, self._torn, self._steps = deps, torn, steps
        self._setup_error, self._setup_waits = setup_error, setup_waits
        self._setup_takes = setup_takes
        self._teardown_error, self._torn_waits = teardown_error, torn_waits

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return list(self._deps)

    def _step(self, step: str) -> None:
        if self._steps is not None:
            self._steps.send(f"{self._name} {step}")

    def setup(self) -> None:
        self._step("setup")
        if self._setup_waits:
            self.stopping.wait(DUE)
        if self._setup_takes is not None:
            self._setup_takes.recv(DUE)
        if self._setup_error is not None:
            raise self._setup_error

    def run(self) -> Any:
        self._step("run")
        if self._park:
            self.stopping.wait()
        if isinstance(self._value, BaseException):
            raise self._value
        return self._value

    def teardown(self) -> None:
        self._step("torn")
        if self._torn is not None:
            self._torn.send(self._name)
        if self._torn_waits is not None:
            # In an empty context, off the stopped token, which ends a Chan wait
            contextvars.Context().run(self._torn_waits.recv, DUE)
        if self._teardown_error is not None:
            raise self._teardown_error


class AsyncProbe(AsyncService):
    """Probe, its steps coroutines on the loop: parked, it awaits its cancel."""

    def __init__(self, lg: Logger, name: str, **kwargs: Any) -> None:
        self._probe = Probe(lg, name, **kwargs)
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._probe.depends_on

    async def _step(self, step: str) -> None:
        if self._probe._steps is not None:
            await self._probe._steps.asend(f"{self._name} {step}")

    async def setup(self) -> None:
        probe = self._probe
        await self._step("setup")
        if probe._setup_waits:
            with contextlib.suppress(asyncio.CancelledError):  # its stop
                await asyncio.Event().wait()
        if probe._setup_takes is not None:
            await probe._setup_takes.arecv(DUE)
        if probe._setup_error is not None:
            raise probe._setup_error

    async def run(self) -> Any:
        probe = self._probe
        await self._step("run")
        if probe._park:
            await asyncio.Event().wait()
        if isinstance(probe._value, BaseException):
            raise probe._value
        return probe._value

    async def teardown(self) -> None:
        probe = self._probe
        await self._step("torn")
        if probe._torn is not None:
            await probe._torn.asend(self._name)
        if probe._torn_waits is not None:
            await off_token(probe._torn_waits.arecv(DUE))
        if probe._teardown_error is not None:
            raise probe._teardown_error


class Gated(Service):
    """Healthy once *gate* has had a value; parks until stopped, or returns
    *value* at once if *returns*."""

    def __init__(
        self,
        lg: Logger,
        name: str,
        gate: Chan[Any],
        *,
        returns: bool = False,
        value: Any = None,
    ) -> None:
        self._lg, self._name, self._gate, self._open = lg, name, gate, False
        self._returns, self._value = returns, value

    @property
    def name(self) -> str:
        return self._name

    def is_healthy(self) -> bool:
        if not self._open:
            try:
                self._gate.recv(timeout=0)
                self._open = True
            except TimeoutError:
                pass
        return self._open

    def run(self) -> Any:
        if self._returns:
            return self._value
        self.stopping.wait()
        return None


class AsyncGated(AsyncService):
    """Gated, its run() a coroutine parked on the loop."""

    def __init__(self, lg: Logger, name: str, gate: Chan[Any]) -> None:
        self._gated = Gated(lg, name, gate)
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    def is_healthy(self) -> bool:
        return self._gated.is_healthy()

    async def run(self) -> None:
        await asyncio.Event().wait()


class Sick(Gated):
    """Its health check raises."""

    def is_healthy(self) -> bool:
        raise RuntimeError("probe down")


class AsyncSick(AsyncGated):
    """AsyncGated, its health check raising."""

    def is_healthy(self) -> bool:
        raise RuntimeError("probe down")


class Deaf(Service):
    """Its run ignores its stop: it returns once *release* has a value. With
    *kid*, it first spawns that child and sends its handle on *kids*."""

    def __init__(
        self,
        lg: Logger,
        name: str,
        release: Chan[Any],
        kid: Service | None = None,
        kids: Chan[Any] | None = None,
    ) -> None:
        self._lg, self._name, self._release = lg, name, release
        self._kid, self._kids = kid, kids

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        if self._kid is not None and self._kids is not None:
            child = self.spawn(self._kid)
            child.healthy(DUE)
            self._kids.send(child)
        # In an empty context, off the task's token: a stop does not end the wait
        contextvars.Context().run(self._release.recv, DUE)


class DeafSick(Deaf):
    """Deaf, its health check raising."""

    def is_healthy(self) -> bool:
        raise RuntimeError("probe down")


class SickToTheEnd(Sick):
    """Sick, its run raising as it is stopped."""

    def run(self) -> Any:
        self.stopping.wait()
        raise OSError("closing")


class AsyncSickToTheEnd(AsyncSick):
    """SickToTheEnd, its run() a coroutine."""

    async def run(self) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("closing")


class Ticker(ScheduledService):
    """Sends each tick's count on *ticks*; the tick numbered *fail_at* raises."""

    interval = 0.0

    def __init__(
        self,
        lg: Logger,
        ticks: Chan[int],
        fail_at: int = 0,
        steps: Chan[str] | None = None,
    ) -> None:
        self._lg, self._ticks, self._fail_at, self._steps = lg, ticks, fail_at, steps
        self._count = 0

    @property
    def name(self) -> str:
        return "ticker"

    def tick(self) -> None:
        self._count += 1
        if self._count == self._fail_at:
            raise RuntimeError("tick broke")
        self._ticks.send(self._count)

    def teardown(self) -> None:
        if self._steps is not None:
            self._steps.send("ticker torn")


def off_token(wait: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """*wait*, in an empty context: the calling task's stop does not end it."""
    loop = asyncio.get_running_loop()
    return loop.create_task(wait, context=contextvars.Context())


def within_due(fn: Callable[[], Any]) -> Any:
    """fn(), on a thread: a call still blocked after DUE seconds fails the
    test rather than hanging it. The deadline is the failure path."""
    outcome: list[tuple[bool, Any]] = []

    def call() -> None:
        try:
            outcome.append((True, fn()))
        except BaseException as e:
            outcome.append((False, e))

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    caller.join(DUE)
    assert outcome, f"still blocked after {DUE}s"
    returned, value = outcome[0]
    if not returned:
        raise value
    return value


def drain(chan: Chan[str], n: int) -> list[str]:
    """The next *n* values on *chan*."""
    return [chan.recv(DUE) for _ in range(n)]
