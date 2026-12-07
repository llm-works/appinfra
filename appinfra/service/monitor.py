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
from ..runtime import (
    Chan,
    ChanClosedError,
    NotRunningError,
    StoppedError,
    StopToken,
    this_task,
)
from .base import Service
from .errors import HealthCheckError
from .facts import Facts
from .messages import Op, tell
from .state import State, Verdict


@dataclass(frozen=True)
class HealthConfig:
    """How a monitor probes the services starting under it."""

    tasks: int = 1  # tasks per monitor, sharing the probes
    interval: float = 0.1  # seconds between two probes of one service

    def __post_init__(self) -> None:
        if self.tasks < 1:
            raise ValueError(f"tasks must be at least 1, got {self.tasks}")
        if self.interval <= 0:
            raise ValueError(f"interval must be positive, got {self.interval}")


DEFAULT_HEALTH = HealthConfig()


class Watching:
    """One run's watch, as the run holds it: *over*, its token, is stopped once
    it has ended, and *error* is what its check raised, read once it is stopped."""

    __slots__ = ("error", "over")

    def __init__(self, over: StopToken) -> None:
        self.over = over
        self.error: BaseException | None = None  # written by the monitor alone


class Watch(NamedTuple):
    """Probe *service* until it is healthy: one run of it, with *facts*, whose
    task's token is *stopping*. Healthy, its fact is settled and the manager at
    *inbox* woken; a check that raises stops the run."""

    service: Service
    facts: Facts
    inbox: Chan[Any]
    stopping: StopToken
    watching: Watching


# The monitor of the calling task: set in the task that starts it, and copied by
# every task spawned from there, a Scheduler worker's jobs included
_MONITOR: contextvars.ContextVar[Chan[Watch]] = contextvars.ContextVar(
    "appinfra_service_monitor"
)


def start_monitor(config: HealthConfig) -> None:
    """Start a monitor as children of the calling task, and publish it to the
    tasks that task spawns from now on."""
    watches: Chan[Watch] = Chan(None, process=False)
    owner = this_task()
    for _ in range(config.tasks):
        owner.spawn(_monitor, watches, config.interval, name="health")
    _MONITOR.set(watches)


def watch(service: Service, facts: Facts, inbox: Chan[Any]) -> Watching:
    """Have the calling task's monitor probe this run of *service*; never
    waits. The probing ends with the run's token.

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
    watching = Watching(service.stopping)
    # A failed check stops the task: the run's own token would not cancel it
    watches.send(Watch(service, facts, inbox, this_task().token, watching))
    return watching


def _monitor(watches: Chan[Watch], interval: float) -> None:
    """A monitor task: probe what *watches* brings until the task is stopped."""
    Monitor(this_task().lg, watches, interval, time.monotonic).run()


class Monitor:
    """Probes each watched run every *interval* seconds, by *clock*, until its
    service is healthy or fails its check, or the watch is over."""

    def __init__(
        self,
        lg: Logger,
        watches: Chan[Watch],
        interval: float,
        clock: Callable[[], float],
    ) -> None:
        self._lg = lg
        self._watches = watches
        self._interval = interval
        self._clock = clock
        self._due: list[tuple[float, int, Watch]] = []  # (when, seq, watch), a heap
        self._seq = itertools.count()  # orders two due at the same time

    def run(self) -> None:
        """Take watches and probe what is due; ends as the task is stopped."""
        while True:
            watched = self._next(self.wait_time())
            while watched is not None:  # every one there: a probe may be slow
                self.take(watched)
                watched = self._next(0)
            self.probe_due()

    def _next(self, timeout: float | None) -> Watch | None:
        """The next watch, None if none comes by *timeout*."""
        try:
            return self._watches.recv(timeout)
        except TimeoutError:
            return None

    def wait_time(self) -> float | None:
        """Seconds until the next probe is due; None if nothing is watched."""
        if not self._due:
            return None
        return max(0.0, self._due[0][0] - self._clock())

    def take(self, watched: Watch) -> None:
        """Watch a run, probed at once."""
        self._schedule(watched, self._clock())

    def probe_due(self) -> None:
        """Probe every run due now, once each: one due again by the time the
        probes took waits for the next call, after the new watches."""
        now = self._clock()
        while self._due and self._due[0][0] <= now:
            self._probe(heapq.heappop(self._due)[2])

    def _schedule(self, watched: Watch, when: float) -> None:
        heapq.heappush(self._due, (when, next(self._seq), watched))

    def _probe(self, watched: Watch) -> None:
        """Probe once: report the service up or failed, or probe it again later."""
        watching = watched.watching
        if watching.over.is_set():
            return
        try:
            healthy = watched.service.is_healthy()
        except BaseException as e:  # a cancel too: the other services' checks go on
            if not watching.over.is_set():  # else its run ended meanwhile
                self._fail(watched, e)
            return
        if watching.over.is_set():  # ended, or told to stop, during the check
            return
        if healthy:
            watched.facts.healthy.settle(Verdict(State.RUNNING, None, None))
            self._tell(watched, Op.CHANGED)  # what waits on it may start
        else:
            self._schedule(watched, self._clock() + self._interval)

    def _fail(self, watched: Watch, error: BaseException) -> None:
        """The check raised *error*: stop the run, and tell what waits for it to
        be healthy, which the run's end may be long in doing."""
        failure = HealthCheckError(watched.facts.name, error)
        watched.watching.error = error  # before the stop: the run reads it then
        # Before the report, which may take long: a run ending meanwhile fails too
        watched.stopping.stop()
        self._tell(watched, Op.CHECK_FAILED, watched.facts.key, failure)
        watched.facts.healthy.settle(Verdict(State.STOPPING, None, failure))

    def _tell(self, watched: Watch, op: Op, *args: Any) -> None:
        """Tell the manager of the service *op*; one that has ended is told
        nothing."""
        try:
            tell(watched.inbox, op, *args)
        except StoppedError:
            raise  # this monitor is stopping: the task ends
        except (ChanClosedError, NotRunningError):
            return  # the services are closed: nothing waits for the report
        except Exception as e:
            extra = {"service": watched.service.name, "exception": e}
            self._lg.warning("service health report failed", extra=extra)
