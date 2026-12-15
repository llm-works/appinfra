# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Measure what services cost: the memory of an idle async service over a plain
asyncio task, the rates a Services starts and stops services, and round trips
between two services."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Callable

from ..log import Logger
from ..runtime import Chan, Promise, Runtime, Target
from ..runtime.bench import (
    Arrivals,
    Latencies,
    TaskCost,
    cancel_all,
    check_count,
    start_latencies,
    start_stamp,
    task_cost,
)
from .base import AsyncService, Service
from .config import Config
from .services import Services
from .task import ServiceTask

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
        """The name it was given."""
        return self._name

    async def run(self) -> None:
        """Park until cancelled."""
        await asyncio.Event().wait()


class IdleSync(Service):
    """Parks its thread on its stop."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        """The name it was given."""
        return self._name

    def run(self) -> None:
        """Park its thread until stopped."""
        self.stopping.wait()


ServiceMaker = Callable[[Logger, str], Service]


def service_cost(rt: Runtime, lg: Logger, count: int) -> TaskCost:
    """Bytes per idle service: *count* plain asyncio tasks parked on the loop of
    *rt* (the base), and what *count* Idle services of a Services on it add."""
    config = Config(target=Target.LOCAL, stop_timeout=DUE)
    return task_cost(
        lambda: _start_plain(rt, count),
        lambda: _start_services(rt, lg, Idle, count, config),
        lambda end: end(),
        count,
    )


def service_rates(
    rt: Runtime, lg: Logger, count: int, make: ServiceMaker, *, target: Target
) -> tuple[float, float]:
    """Services per second a Services on *rt* spawns and has ready, over
    *count* idle ones *make* makes, on *target*, and services per second a
    cancel() of each, then a wait for each, stops."""
    end, services = _manager(rt, Config(target=target, stop_timeout=DUE))
    try:
        began = time.perf_counter()
        tasks = _spawn_ready(services, lg, make, count)
        start = count / (time.perf_counter() - began)
        began = time.perf_counter()
        cancel_all(tasks)
        return start, count / (time.perf_counter() - began)
    finally:
        end()


def service_stop_all_rate(
    rt: Runtime, lg: Logger, count: int, make: ServiceMaker, *, target: Target
) -> float:
    """Services per second one cancel() of their Services stops, over *count*
    idle ones *make* makes, on *target*: in reverse dependency order, which
    none of these have."""
    end = _start_services(rt, lg, make, count, Config(target=target, stop_timeout=DUE))
    began = time.perf_counter()
    end()
    return count / (time.perf_counter() - began)


class Stamp(AsyncService):
    """Returns start_stamp() from run(): when its run began."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        """The name it was given."""
        return self._name

    async def run(self) -> float:
        """start_stamp(), at once."""
        return start_stamp()


class StampSync(Service):
    """Returns start_stamp() from run(), on its thread."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        """The name it was given."""
        return self._name

    def run(self) -> float:
        """start_stamp(), at once."""
        return start_stamp()


def service_latencies(
    rt: Runtime, lg: Logger, count: int, make: ServiceMaker, *, target: Target
) -> Latencies:
    """Latencies from a spawn() into a running Services on *rt* to its
    service's run() of *count* services *make* makes (Stamp, StampSync), on
    *target*, spawned one at a time."""
    end, services = _manager(rt, Config(target=target, stop_timeout=DUE))
    names = itertools.count()
    try:
        return start_latencies(
            lambda: services.spawn(make(lg, f"stamp-{next(names)}")), count
        )
    finally:
        end()


class _Doubler(AsyncService):
    """Answers each value on *inbox* with it doubled, on *outbox*."""

    def __init__(self, lg: Logger, inbox: Chan[int], outbox: Chan[int]) -> None:
        self._lg, self._inbox, self._outbox = lg, inbox, outbox

    @property
    def name(self) -> str:
        """``doubler``."""
        return "doubler"

    async def run(self) -> None:
        """Answer requests until cancelled."""
        async for value in self._inbox:
            await self._outbox.asend(value * 2)


class _Caller(AsyncService):
    """Makes *count* round trips to the doubler, and settles *rate* with how
    many per second; then parks."""

    depends_on = ("doubler",)

    def __init__(
        self, lg: Logger, inbox: Chan[int], outbox: Chan[int], count: int
    ) -> None:
        self._lg, self._inbox, self._outbox = lg, inbox, outbox
        self._count = count
        self.rate: Promise[float] = Promise()

    @property
    def name(self) -> str:
        """``caller``."""
        return "caller"

    async def run(self) -> None:
        """Make the round trips, settle the rate, then park until cancelled."""
        try:
            began = time.perf_counter()
            for i in range(self._count):
                await self._inbox.asend(i)
                await self._outbox.arecv()
            self.rate.settle(self._count / (time.perf_counter() - began))
        except Exception as e:
            self.rate.fail(e)
        await asyncio.Event().wait()


def service_round_trip_rate(
    rt: Runtime, lg: Logger, count: int, *, target: Target
) -> float:
    """Round trips per second, *count* of them, from an async service to
    another and back, both on *target* of *rt*, over two channels."""
    check_count(count)
    inbox, outbox = Chan[int](1), Chan[int](1)
    caller = _Caller(lg, inbox, outbox, count)
    end, services = _manager(rt, Config(target=target, stop_timeout=DUE))
    try:
        services.spawn(caller)
        services.spawn(_Doubler(lg, inbox, outbox))
        return caller.rate.wait(300.0)
    finally:
        end()


def _start_services(
    rt: Runtime, lg: Logger, make: ServiceMaker, count: int, config: Config
) -> End:
    """Start a Services on *rt* and *count* services *make* makes, and wait
    until each is ready; returns what stops them all."""
    end, services = _manager(rt, config)
    try:
        _spawn_ready(services, lg, make, count)
    except BaseException:
        end()
        raise
    return end


def _spawn_ready(
    services: Services, lg: Logger, make: ServiceMaker, count: int
) -> list[ServiceTask]:
    """Spawn *count* services *make* makes into *services*, and wait until
    each is ready; returns their tasks."""
    check_count(count)
    tasks = [services.spawn(make(lg, f"idle-{i}")) for i in range(count)]
    for task in tasks:
        task.wait_ready(DUE)
    return tasks


def _manager(rt: Runtime, config: Config) -> tuple[End, Services]:
    """Start a Services on *rt*; returns what stops it, and the Services."""
    services = Services.start(rt, config)

    def end() -> None:
        if not services.cancel().join(DUE):
            raise TimeoutError(f"the services did not stop in {DUE} s")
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

    async def cancel() -> None:
        for task in plain:
            task.cancel()
        await asyncio.gather(*plain, return_exceptions=True)

    def end() -> None:
        rt.spawn(cancel, target=Target.LOCAL).wait(DUE)

    if not arrivals.all.wait(DUE):
        end()
        raise TimeoutError(f"{count:,} asyncio tasks did not all start in {DUE} s")
    return end
