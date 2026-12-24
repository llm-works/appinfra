# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services the service tests run: module level, so they pickle to a
Scheduler's workers, and reporting their steps on a process Chan."""

from __future__ import annotations

import asyncio
import gc
import os
import threading
import weakref
from typing import Any

from appinfra.log import Logger
from appinfra.runtime import Chan, StoppedError, Target
from appinfra.service import AsyncService, RestartPolicy, ScheduledService, Service

# Seconds a wait may take at most, a worker's start included: the failure path
DUE = 30.0


class Probe(Service):
    """Reports "<step>" on *steps* for setup, ready, run and finalize.

    *value*: what run() returns, or raises if an exception. *park*: run() waits
    for its stop first. *announces*: it calls ready() itself, as run() begins.
    *never_ready*: it announces readiness, and never does. *setup_waits*: setup()
    waits for its stop. *setup_error*, *finalize_error*: raised there. *dies_in*:
    "setup" or "run", which ends its worker's process; in run(), once a value
    comes on *go*. *hold*: finalize() then waits for a value on it, so the task
    does not end before. *retires_in*: "setup", "run" or "finalize", which calls
    retire(), then waits for a value on *go*, if given.
    """

    def __init__(
        self,
        lg: Logger,
        name: str,
        steps: Chan[str],
        *,
        value: Any = None,
        park: bool = False,
        announces: bool = False,
        never_ready: bool = False,
        setup_waits: bool = False,
        setup_error: BaseException | None = None,
        finalize_error: BaseException | None = None,
        dies_in: str | None = None,
        go: Chan[None] | None = None,
        hold: Chan[None] | None = None,
        retires_in: str | None = None,
    ) -> None:
        self._lg, self._name, self._steps = lg, name, steps
        self._value, self._park = value, park
        # Per object here, not per class
        self.announces_ready = announces or never_ready  # type: ignore[misc]
        self._never_ready = never_ready
        self._setup_waits, self._setup_error = setup_waits, setup_error
        self._finalize_error, self._dies_in, self._go = finalize_error, dies_in, go
        self._hold, self._retires_in = hold, retires_in

    @property
    def name(self) -> str:
        return self._name

    def _retires(self, step: str) -> None:
        """Retire, if it does so in *step*."""
        if self._retires_in == step:
            self.retire()
            if self._go is not None:
                self._go.recv(timeout=DUE)

    def setup(self) -> None:
        self._steps.send("setup", timeout=DUE)
        self._retires("setup")
        if self._dies_in == "setup":
            os._exit(1)
        if self._setup_waits:
            self.stopping.wait(DUE)
        if self._setup_error is not None:
            raise self._setup_error

    def run(self) -> Any:
        self._steps.send("run", timeout=DUE)
        self._retires("run")
        announces = self.announces_ready and not self._never_ready
        if announces and not isinstance(self._value, BaseException):
            self.ready()
        if self._dies_in == "run":
            assert self._go is not None, "it dies once told"
            self._go.recv(timeout=DUE)
            os._exit(1)
        if self._park:
            self.stopping.wait(DUE)
        if isinstance(self._value, BaseException):
            raise self._value
        return self._value

    def finalize(self) -> None:
        self._steps.send("finalize", timeout=DUE)
        self._retires("finalize")
        if self._hold is not None:
            self._hold.recv(timeout=DUE)
        if self._finalize_error is not None:
            raise self._finalize_error


class AsyncProbe(AsyncService):
    """Reports its steps on *steps*; run() returns *value* once stopped."""

    def __init__(self, lg: Logger, name: str, steps: Chan[str], value: Any) -> None:
        self._lg, self._name, self._steps, self._value = lg, name, steps, value

    @property
    def name(self) -> str:
        return self._name

    async def setup(self) -> None:
        await self._steps.asend("setup")

    async def run(self) -> Any:
        await self._steps.asend("run")
        await self.stopping.stopped()
        return self._value

    async def finalize(self) -> None:
        await self._steps.asend("finalize")


class TurnsCancel(AsyncProbe):
    """Retires in *value*, "setup" or "run", and raises the cancel it then
    waits for as a StoppedError."""

    async def setup(self) -> None:
        if self._value == "setup":
            await self.run()

    async def run(self) -> None:
        self.retire()
        try:
            await self._steps.asend("retired")
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise StoppedError() from None


class Ticks(ScheduledService):
    """Reports "tick" on *steps* each tick, every *interval* seconds; a full
    *steps* holds the next tick until it is read, or the service stopped."""

    def __init__(self, lg: Logger, name: str, steps: Chan[str], interval: float):
        self._lg, self._name, self._steps = lg, name, steps
        self.interval = interval

    @property
    def name(self) -> str:
        return self._name

    def tick(self) -> None:
        self._steps.send("tick", timeout=DUE, stop=self.stopping)


class Crashes(Service):
    """Reports its pid on *steps* as it runs, then takes orders on *go*:
    "ready" announces it ready, "fail" raises, "die" ends its process.
    Returns at its stop."""

    announces_ready = True

    def __init__(self, lg: Logger, name: str, steps: Chan[int], go: Chan[str]):
        self._lg, self._name, self._steps, self._go = lg, name, steps, go

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self._steps.send(os.getpid(), timeout=DUE)
        while True:
            try:
                order = self._go.recv(stop=self.stopping)
            except StoppedError:
                return
            if order == "die":
                os._exit(1)
            if order == "fail":
                raise RuntimeError("told to fail")
            self.ready()


class Vanishes(Service):
    """Retires, and ends its process at once."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.retire()
        os._exit(1)


class AsyncVanishes(Vanishes, AsyncService):
    """Vanishes on its event loop."""

    async def run(self) -> None:  # type: ignore[override]
        Vanishes.run(self)


class CrashesAlone(Crashes):
    """A Crashes whose class gives where it runs and how it restarts."""

    default_target = Target.ISOLATED
    restart_policy = RestartPolicy(delay=0.0)


class Stubborn(Service):
    """Reports "run" on *steps*, then ignores its stop: only a kill ends it."""

    def __init__(self, lg: Logger, name: str, steps: Chan[str]) -> None:
        self._lg, self._name, self._steps = lg, name, steps

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self._steps.send("run", timeout=DUE)
        threading.Event().wait()


class LetsGo(Service):
    """Reports on *steps* whether its process still holds its readiness: in
    setup(), before it is ready, and in run(), once it is: "held" or "released"."""

    def __init__(self, lg: Logger, name: str, steps: Chan[str]) -> None:
        self._lg, self._name, self._steps = lg, name, steps

    @property
    def name(self) -> str:
        return self._name

    def setup(self) -> None:
        handoff = self._announce.__self__._ready  # type: ignore[attr-defined]
        # Its channel, in a worker the proxy whose end releases the export
        self._readiness = weakref.ref(handoff[0]._chan)
        self._report()

    def run(self) -> None:
        self._report()
        self.stopping.wait(DUE)

    def _report(self) -> None:
        gc.collect()
        held = self._readiness() is not None
        self._steps.send("held" if held else "released", timeout=DUE)


class SlowFinalize(AsyncService):
    """run() returns at once; finalize() reports "finalize", waits for a value
    on *go*, then reports "finalized"."""

    def __init__(self, lg: Logger, name: str, steps: Chan[str], go: Chan[None]):
        self._lg, self._name, self._steps, self._go = lg, name, steps, go

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        pass

    async def finalize(self) -> None:
        await self._steps.asend("finalize")
        await self._go.arecv(timeout=DUE)
        await self._steps.asend("finalized")


class Tier(Service):
    """Reports "<name> <step>" on *steps* for setup, run and finalize; run()
    waits for its stop. Starts after the services named in *depends_on*."""

    def __init__(
        self, lg: Logger, name: str, steps: Chan[str], depends_on: tuple[str, ...] = ()
    ) -> None:
        self._lg, self._name, self._steps = lg, name, steps
        self.depends_on = depends_on

    @property
    def name(self) -> str:
        return self._name

    def setup(self) -> None:
        self._steps.send(f"{self._name} setup", timeout=DUE)

    def run(self) -> None:
        self._steps.send(f"{self._name} run", timeout=DUE)
        self.stopping.wait(DUE)

    def finalize(self) -> None:
        self._steps.send(f"{self._name} finalize", timeout=DUE)


class AsyncTier(AsyncService):
    """Tier as an AsyncService: its readiness is told from an event loop."""

    def __init__(
        self, lg: Logger, name: str, steps: Chan[str], depends_on: tuple[str, ...] = ()
    ) -> None:
        self._lg, self._name, self._steps = lg, name, steps
        self.depends_on = depends_on

    @property
    def name(self) -> str:
        return self._name

    async def setup(self) -> None:
        await self._steps.asend(f"{self._name} setup")

    async def run(self) -> None:
        await self._steps.asend(f"{self._name} run")
        await self.stopping.stopped()

    async def finalize(self) -> None:
        await self._steps.asend(f"{self._name} finalize")
