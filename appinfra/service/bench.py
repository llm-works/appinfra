# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Measure what async services on one event loop cost: memory per service, the rate
Services spawns and stops them, and the request/reply rate between two of them.
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass

from ..log import Logger
from ..runtime import Chan, Runtime
from ..runtime.bench import Arrivals, bytes_per_warmed, check_count
from .base import AsyncService
from .handles import Handle
from .services import Services
from .state import State

# Seconds each service may take to stop, when Services closes
STOP_TIMEOUT = 60.0

ServiceMaker = Callable[[int, Arrivals], AsyncService]
"""Makes the i-th service of a run, which calls arrive() once its run() has started."""

Requests = Chan[tuple[int, Chan[int]]]
"""What a Doubler answers: a value, and the Chan its reply goes back on."""


class Minimal(AsyncService):
    """Holds nothing of its own: parks on an event all services share."""

    def __init__(
        self, lg: Logger, i: int, arrivals: Arrivals, shared: asyncio.Event
    ) -> None:
        """The *i*-th service, counted in *arrivals*, parking on *shared*."""
        self._lg = lg
        self._i = i
        self._arrivals = arrivals
        self._shared = shared

    @property
    def name(self) -> str:
        """``minimal-<i>``."""
        return f"minimal-{self._i}"

    async def run(self) -> None:
        """Arrive, then park on the shared event."""
        self._arrivals.arrive()
        await self._shared.wait()


class Doubler(AsyncService):
    """Replies to each request with its value doubled."""

    def __init__(self, lg: Logger, requests: Requests) -> None:
        """Answer the requests arriving on *requests*."""
        self._lg = lg
        self._requests = requests

    @property
    def name(self) -> str:
        """``doubler``."""
        return "doubler"

    async def run(self) -> None:
        """Answer requests until stopped."""
        async for value, reply in self._requests:
            await reply.asend(value * 2)


@dataclass(frozen=True)
class Cost:
    """Bytes per idle service: asyncio's part and the framework's."""

    asyncio: float
    framework: float

    @property
    def net(self) -> float:
        """What a service costs on the loop, before what it holds."""
        return self.asyncio + self.framework


def minimal_maker(lg: Logger) -> ServiceMaker:
    """A maker of Minimal services sharing one event: for memory measurements."""
    return functools.partial(Minimal, lg, shared=asyncio.Event())


def parked_maker(lg: Logger) -> ServiceMaker:
    """A maker of Minimal services each parked on an event of its own: for rates."""

    def make(i: int, arrivals: Arrivals) -> AsyncService:
        return Minimal(lg, i, arrivals, asyncio.Event())

    return make


def spawn_services(
    services: Services, make: ServiceMaker, count: int
) -> tuple[list[Handle], float]:
    """Spawn *count* services into *services* and wait until each run() has
    started; returns their handles, and the services started per second."""
    arrivals = Arrivals(count)
    made = [make(i, arrivals) for i in range(count)]
    began = time.perf_counter()
    handles = [services.spawn(service) for service in made]
    if not arrivals.all.wait(timeout=60.0):
        raise TimeoutError(f"{count:,} services did not all start in 60 s")
    return handles, count / (time.perf_counter() - began)


def stop_services(handles: list[Handle]) -> float:
    """Stop *handles* one by one; returns the services stopped per second."""
    began = time.perf_counter()
    for handle in handles:
        handle.stop()
    return len(handles) / (time.perf_counter() - began)


def runtime_rates(lg: Logger, make: ServiceMaker, count: int) -> tuple[float, float]:
    """Services per second Services of its own spawns, and stops in one close()."""
    arrivals = Arrivals(count)
    with Runtime(lg) as rt:
        services = Services(lg, rt, on=rt, stop_timeout=STOP_TIMEOUT)
        began = time.perf_counter()
        for i in range(count):
            services.spawn(make(i, arrivals))
        if not arrivals.all.wait(timeout=60.0):
            raise TimeoutError(f"{count:,} spawned services did not all start in 60 s")
        spawn = count / (time.perf_counter() - began)
        began = time.perf_counter()
        services.close()
        stop = count / (time.perf_counter() - began)
    return spawn, stop


def start_plain(
    tasks: Runtime, make: ServiceMaker, count: int
) -> list[asyncio.Task[None]]:
    """Run *count* services' run() as plain asyncio tasks on the loop of *tasks*."""
    arrivals = Arrivals(count)
    services = [make(i, arrivals) for i in range(count)]

    async def spawn() -> list[asyncio.Task[None]]:
        return [asyncio.create_task(s.run()) for s in services]

    plain: list[asyncio.Task[None]] = tasks.spawn(spawn).wait(timeout=60.0)
    if not arrivals.all.wait(timeout=60.0):
        raise TimeoutError(f"{count:,} tasks did not all start in 60 s")
    return plain


def end_plain(tasks: Runtime, plain: list[asyncio.Task[None]]) -> None:
    """Cancel the asyncio tasks *plain* on the loop of *tasks*, and await their end."""

    async def end() -> None:
        for task in plain:
            task.cancel()
        await asyncio.gather(*plain, return_exceptions=True)

    tasks.spawn(end).wait(timeout=60.0)


def _check_idle(handles: list[Handle]) -> None:
    """Raise RuntimeError if one of the measured services has failed."""
    failed = [h for h in handles if h.state == State.FAILED]
    if failed:
        raise RuntimeError(
            f"{len(failed):,} of {len(handles):,} measured services failed, "
            f"first: '{failed[0].name}'"
        )


def service_cost(tasks: Runtime, services: Services, lg: Logger, count: int) -> Cost:
    """The cost of an idle service, over *count* run as plain asyncio tasks on
    the loop of *tasks* and again spawned into *services*."""
    make = minimal_maker(lg)
    plain, aio = bytes_per_warmed(
        lambda: start_plain(tasks, make, count),
        lambda started: end_plain(tasks, started),
        count,
    )
    end_plain(tasks, aio)
    del aio
    make = minimal_maker(lg)
    net, (handles, _) = bytes_per_warmed(
        lambda: spawn_services(services, make, count),
        lambda started: stop_services(started[0]),
        count,
    )
    _check_idle(handles)
    stop_services(handles)
    return Cost(asyncio=plain, framework=net - plain)


class _Caller(AsyncService):
    """Sends *count* requests to a Doubler; reports round trips per second in *rate*."""

    def __init__(
        self, lg: Logger, requests: Requests, count: int, rate: Future[float]
    ) -> None:
        self._lg = lg
        self._requests = requests
        self._count = count
        self._rate = rate

    @property
    def name(self) -> str:
        """``caller``."""
        return "caller"

    @property
    def depends_on(self) -> list[str]:
        """The Doubler it calls."""
        return ["doubler"]

    async def run(self) -> None:
        """Make the round trips, report their rate, then park until stopped."""
        try:
            began = time.perf_counter()
            for i in range(self._count):
                reply: Chan[int] = Chan(1)
                await self._requests.asend((i, reply), timeout=5.0)
                await reply.arecv(timeout=5.0)
            self._rate.set_result(self._count / (time.perf_counter() - began))
        except Exception as e:
            self._rate.set_exception(e)
        await asyncio.Event().wait()


def round_trip_rate(lg: Logger, count: int) -> float:
    """Round trips per second, over *count*, from a caller service to a Doubler."""
    check_count(count)
    requests: Requests = Chan(1)
    rate: Future[float] = Future()
    with (
        Runtime(lg) as rt,
        Services(lg, rt, on=rt, stop_timeout=STOP_TIMEOUT) as services,
    ):
        services.spawn(_Caller(lg, requests, count, rate))
        services.spawn(Doubler(lg, requests)).healthy(timeout=5.0)
        return rate.result(timeout=300.0)
