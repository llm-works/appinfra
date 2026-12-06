# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The health monitor: one per Services, or per worker of a Scheduler, it probes
the is_healthy() of every service starting there until it holds, so no service
has a task for it."""

from __future__ import annotations

import contextvars
import heapq
import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

from ..log import Logger
from ..runtime import Chan, ChanClosedError, NotRunningError, StoppedError, this_task
from .base import Service
from .messages import Op, tell
from .state import State


@dataclass(frozen=True)
class HealthConfig:
    """How each process's monitor probes the services starting there."""

    tasks: int = 1  # monitor tasks per process, sharing the probes
    interval: float = 0.1  # seconds between two probes of one service

    def __post_init__(self) -> None:
        if self.tasks < 1:
            raise ValueError(f"tasks must be at least 1, got {self.tasks}")
        if self.interval <= 0:
            raise ValueError(f"interval must be positive, got {self.interval}")


DEFAULT_HEALTH = HealthConfig()


class Watch(NamedTuple):
    """Probe *service* until it is healthy, reporting to *inbox* as *key*."""

    service: Service
    key: int
    inbox: Chan[Any]


class Unwatch(NamedTuple):
    """Probe *service* no more: its run has ended."""

    service: Service


# This process's monitor: set in the task that starts it, and copied by every
# task spawned from there, a Scheduler worker's jobs included
_MONITOR: contextvars.ContextVar[Chan[Watch | Unwatch]] = contextvars.ContextVar(
    "appinfra_service_monitor"
)


def start_monitor(config: HealthConfig) -> None:
    """Start this process's monitor as children of the calling task, and
    publish it to the tasks that task spawns from now on."""
    watches: Chan[Watch | Unwatch] = Chan(None, process=False)
    owner = this_task()
    for _ in range(config.tasks):
        owner.spawn(_monitor, watches, config.interval, name="health")
    _MONITOR.set(watches)


def watch(service: Service, key: int, inbox: Chan[Any]) -> None:
    """Have this process's monitor probe *service*; never waits.

    Raises:
        RuntimeError: If the process has no monitor.
    """
    watches = _MONITOR.get(None)
    if watches is None:
        raise RuntimeError(
            f"service '{service.name}' has a health check, and its process no "
            "health monitor: a Scheduler it runs on needs "
            "hooks=service.WorkerHooks()"
        )
    watches.send(Watch(service, key, inbox))


def unwatch(service: Service) -> None:
    """Have this process's monitor drop *service*; never waits."""
    watches = _MONITOR.get(None)
    if watches is not None:
        watches.send(Unwatch(service))


def _monitor(watches: Chan[Watch | Unwatch], interval: float) -> None:
    """A monitor task: probe what *watches* brings until the task is stopped."""
    Monitor(this_task().lg, watches, interval, time.monotonic).run()


class Monitor:
    """Probes each watched service every *interval* seconds, by *clock*,
    until it is healthy, fails its check, stops, or is unwatched."""

    def __init__(
        self,
        lg: Logger,
        watches: Chan[Watch | Unwatch],
        interval: float,
        clock: Callable[[], float],
    ) -> None:
        self._lg = lg
        self._watches = watches
        self._interval = interval
        self._clock = clock
        # By the service's id(): its watch, and the seq of its one live entry in
        # _due; an entry with another seq is stale (unwatched, or the id reused)
        self._watched: dict[int, tuple[Watch, int]] = {}
        self._due: list[tuple[float, int, int]] = []  # (when, seq, id), a heap
        self._seq = itertools.count()  # also orders two due at the same time

    def run(self) -> None:
        """Take watches and probe what is due; ends as the task is stopped."""
        while True:
            message = self._next(self.wait_time())
            if message is not None:
                self.take(message)
            self.probe_due()

    def _next(self, timeout: float | None) -> Watch | Unwatch | None:
        """The next watch or unwatch, None if none comes by *timeout*."""
        try:
            return self._watches.recv(timeout)
        except TimeoutError:
            return None

    def wait_time(self) -> float | None:
        """Seconds until the next probe is due; None if nothing is watched."""
        if not self._due:
            return None
        return max(0.0, self._due[0][0] - self._clock())

    def take(self, message: Watch | Unwatch) -> None:
        """Watch a service, probed at once; or drop one."""
        ident = id(message.service)
        if isinstance(message, Unwatch):
            self._watched.pop(ident, None)  # its entry in the heap is skipped
            return
        self._schedule(ident, message, self._clock())

    def probe_due(self) -> None:
        """Probe every service whose probe is due."""
        while self._due and self._due[0][0] <= self._clock():
            _, seq, ident = heapq.heappop(self._due)
            entry = self._watched.get(ident)
            if entry is not None and entry[1] == seq:
                self._probe(ident, entry[0])

    def _schedule(self, ident: int, watched: Watch, when: float) -> None:
        seq = next(self._seq)
        self._watched[ident] = (watched, seq)
        heapq.heappush(self._due, (when, seq, ident))

    def _probe(self, ident: int, watched: Watch) -> None:
        """Probe once: report the service up or failed, or probe it again later."""
        service = watched.service
        if service.stopping.is_set():
            del self._watched[ident]
            return
        try:
            healthy = service.is_healthy()
        except Exception as e:
            del self._watched[ident]
            self._report(
                watched, Op.UNHEALTHY, e
            )  # before the stop, whose end fails it
            service.stopping.stop()
            return
        if healthy:
            del self._watched[ident]
            self._report(watched, Op.MOVED, State.RUNNING)
        else:
            self._schedule(ident, watched, self._clock() + self._interval)

    def _report(self, watched: Watch, op: Op, arg: Any) -> None:
        """Tell the manager; one that has ended is told nothing."""
        try:
            tell(watched.inbox, op, watched.key, arg)
        except StoppedError:
            raise  # this monitor is stopping: the task ends
        except (ChanClosedError, NotRunningError):
            return  # the services are closed: nothing waits for the report
        except Exception as e:
            extra = {"service": watched.service.name, "exception": e}
            self._lg.warning("service health report failed", extra=extra)
