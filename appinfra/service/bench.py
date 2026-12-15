# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Measure what services cost: the memory of an idle async service over a plain
asyncio task, and the rates a Services starts and stops services."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from ..log import Logger
from ..runtime import Runtime, Target
from ..runtime.bench import Arrivals, TaskCost, check_count
from ..runtime.bench.measure import task_cost
from .base import AsyncService, Service
from .config import Config
from .services import Services

# Seconds a bench waits for its services to start, or to stop: the failure path
DUE = 60.0

# Ends what a start began
End = Callable[[], None]


class Idle(AsyncService):
    """Parks on an event of its own, as the plain tasks it is measured
    against: its stop cancels run()."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        await asyncio.Event().wait()


class IdleSync(Service):
    """Parks its thread on its stop."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.stopping.wait()


ServiceMaker = Callable[[Logger, str], Service]


def service_cost(rt: Runtime, lg: Logger, count: int) -> TaskCost:
    """Bytes per idle service: *count* plain asyncio tasks parked on the loop of
    *rt* (the base), and what *count* Idle services of a Services on it add."""
    config = Config(target=Target.LOCAL, stop_timeout=DUE)
    return task_cost(
        lambda: _start_plain(rt, count),
        lambda: _start_services(rt, lg, Idle, count, config)[0],
        lambda end: end(),
        count,
    )


def service_rates(
    rt: Runtime, lg: Logger, count: int, *, target: Target, sync: bool = False
) -> tuple[float, float]:
    """Services per second a Services on *rt* spawns and has ready, over
    *count* idle ones on *target* (sync ones with *sync*), and services per
    second its one cancel() then stops."""
    check_count(count)
    make: ServiceMaker = IdleSync if sync else Idle
    config = Config(target=target, stop_timeout=DUE)
    began = time.perf_counter()
    end, _ = _start_services(rt, lg, make, count, config)
    start = count / (time.perf_counter() - began)
    began = time.perf_counter()
    end()
    return start, count / (time.perf_counter() - began)


def _start_services(
    rt: Runtime, lg: Logger, make: ServiceMaker, count: int, config: Config
) -> tuple[End, Services]:
    """Start a Services on *rt* and *count* services *make* makes, and wait
    until each is ready; returns what stops them all, and the Services."""
    check_count(count)
    services = Services.start(rt, config)
    tasks = [services.spawn(make(lg, f"idle-{i}")) for i in range(count)]
    for task in tasks:
        task.wait_ready(DUE)

    def end() -> None:
        if not services.cancel().join(DUE):
            raise TimeoutError(f"{count:,} services did not stop in {DUE} s")
        services.wait(0)  # a stop that raised is raised here

    return end, services


def _start_plain(rt: Runtime, count: int) -> End:
    """Start *count* plain asyncio tasks on the loop of *rt*, each parked;
    returns what cancels them and waits for their end."""
    check_count(count)
    arrivals = Arrivals(count)

    async def park() -> None:
        arrivals.arrive()
        await asyncio.Event().wait()

    async def spawn() -> list[asyncio.Task[None]]:
        return [asyncio.create_task(park()) for _ in range(count)]

    plain = rt.spawn(spawn, target=Target.LOCAL).wait(DUE)
    if not arrivals.all.wait(DUE):
        raise TimeoutError(f"{count:,} asyncio tasks did not all start in {DUE} s")

    async def cancel() -> None:
        for task in plain:
            task.cancel()
        await asyncio.gather(*plain, return_exceptions=True)

    return lambda: rt.spawn(cancel, target=Target.LOCAL).wait(DUE)
