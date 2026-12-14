# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services the service tests run: module level, so they pickle to a
Scheduler's workers, and reporting their steps on a process Chan."""

from __future__ import annotations

from typing import Any

from appinfra.log import Logger
from appinfra.runtime import Chan
from appinfra.service import AsyncService, ScheduledService, Service

# Seconds a wait may take at most, a worker's start included: the failure path
DUE = 30.0


class Probe(Service):
    """Reports "<step>" on *steps* for setup, ready, run and teardown.

    *value*: what run() returns, or raises if an exception. *park*: run() waits
    for its stop first. *announces*: it calls ready() itself, as run() begins.
    *setup_waits*: setup() waits for its stop. *setup_error*, *teardown_error*:
    raised there.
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
        setup_waits: bool = False,
        setup_error: BaseException | None = None,
        teardown_error: BaseException | None = None,
    ) -> None:
        self._lg, self._name, self._steps = lg, name, steps
        self._value, self._park = value, park
        self.announces_ready = announces  # type: ignore[misc]  # per object here
        self._setup_waits, self._setup_error = setup_waits, setup_error
        self._teardown_error = teardown_error

    @property
    def name(self) -> str:
        return self._name

    def setup(self) -> None:
        self._steps.send("setup", timeout=DUE)
        if self._setup_waits:
            self.stopping.wait(DUE)
        if self._setup_error is not None:
            raise self._setup_error

    def run(self) -> Any:
        self._steps.send("run", timeout=DUE)
        if self.announces_ready and not isinstance(self._value, BaseException):
            self.ready()
        if self._park:
            self.stopping.wait(DUE)
        if isinstance(self._value, BaseException):
            raise self._value
        return self._value

    def teardown(self) -> None:
        self._steps.send("teardown", timeout=DUE)
        if self._teardown_error is not None:
            raise self._teardown_error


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

    async def teardown(self) -> None:
        await self._steps.asend("teardown")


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
