# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What keeps a server's subprocess running: each run a process task of a
runtime, started again after a failure as the restarts allow."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ....log import Logger
from ....runtime import Chan, Runtime, StoppedError, Target, Task, TaskDone, this_task
from ....runtime.core.task import _current_stop
from ..errors import StartError, StartTimeoutError

# Seconds a cancelled watcher is given to end: it wakes at once, this bounds a hung one
WATCHER_GRACE = 1.0


@dataclass(frozen=True)
class Restarts:
    """When a run that failed is started again."""

    enabled: bool
    limit: int  # restarts in a row: a run that serves starts the count again; 0 for no limit
    delay: float  # seconds from a failure to the next run

    def allow(self, done: int) -> bool:
        """True if a restart may follow *done* restarts."""
        return self.enabled and (self.limit == 0 or done < self.limit)


# Starts a run: its task, which sends the port it serves on, then its end, on the Chan
Launch = Callable[[Chan[Any]], Task]


class Supervisor:
    """Runs a server's subprocess through *launch*, on *rt*, and starts it
    again after a failure as *restarts* allow; a run that ends cleanly, an
    interrupt's say, is not started again. *ended* is called as each run
    is seen to end, or is stopped; it must not wait."""

    def __init__(
        self,
        lg: Logger,
        rt: Runtime,
        name: str,
        launch: Launch,
        restarts: Restarts,
        ended: Callable[[], None],
    ) -> None:
        self._lg = lg
        self._rt = rt
        self._name = name
        self._launch = launch
        self._restarts = restarts
        self._report_end = ended
        self._lock = threading.Lock()  # the current run, between stop() and a restart
        self._stopped = False  # by stop(): no run starts after it
        self._task: Task | None = None  # the current run's, None between runs
        self._port = 0  # the port the current run serves on, once it does
        self._watcher: Task | None = None  # follows the runs once the first serves

    @property
    def task(self) -> Task | None:
        """The current run's task; None while none runs."""
        return self._live()

    @property
    def port(self) -> int:
        """The port the current run serves on; 0 while none does."""
        return self._port if self._live() is not None else 0

    @property
    def running(self) -> bool:
        """True while a run is under way or one may start again."""
        watcher = self._watcher
        return self._live() is not None or (watcher is not None and watcher.alive())

    def _live(self) -> Task | None:
        """The current run's task while it is alive: one ended with the
        runtime is never seen ending by its stopped watcher."""
        task = self._task
        return task if task is not None and task.alive() else None

    def start(self, timeout: float) -> None:
        """Start the first run, return once it serves, and follow the runs.

        Raises:
            StartError: If it ended before it served, or stop() came first.
            StartTimeoutError: If it did not serve within *timeout* seconds; a
                StartError, and a TimeoutError.
            StoppedError: If the calling task is stopped; the run goes on.
        """
        events: Chan[Any] = Chan(None)
        self._run(events)
        try:
            event = events.recv(timeout, stop=_current_stop())
        except TimeoutError:
            why = f"{self._name}: not serving after {timeout}s"
            raise StartTimeoutError(why) from None
        if isinstance(event, TaskDone):
            self._ended(event)
            if self._stopped:
                raise StartError(f"{self._name}: stopped while starting")
            why = f"{self._name}: ended before it served: {event.error}"
            raise StartError(why) from event.error
        # Under the lock: a stop() before it fails the start, one after it
        # finds the watcher to cancel
        with self._lock:
            if self._stopped:
                raise StartError(f"{self._name}: stopped while starting")
            self._port = event
            name = f"{self._name}-runs"
            self._watcher = self._rt.spawn(
                self._watch, events, name=name, target=Target.LOCAL
            )

    def wait(self) -> None:
        """Wait until no run will start again.

        Raises:
            StoppedError: If the calling task is stopped; the runs go on.
            Exception: The last run's failure, once no restart was left.
        """
        watcher = self._watcher
        if watcher is None:
            return
        watcher.join(stop=_current_stop())
        watcher.wait()

    def stop(self, timeout: float) -> None:
        """Start no run again, and stop the current one; one still running
        after *timeout* seconds is killed, and waited for up to the runtime's
        kill_timeout more.

        Raises:
            TimeoutError: If the run outlived its kill. It is lost: a later
                stop() has none to stop.
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            self._stopped = True
            task, self._task, self._port = self._task, None, 0
        watcher = self._watcher
        if watcher is not None:
            watcher.cancel()
        if task is not None:
            try:
                _end(task, timeout)
            finally:
                self._report_end()  # its cancelled watcher does not see it end
        # Cancelled first, it ends at once; one that has not keeps running true
        grace = max(_left(deadline), WATCHER_GRACE)
        if watcher is not None and not watcher.join(grace):
            self._lg.warning(
                "server watcher did not stop", extra={"server": self._name}
            )

    def _run(self, events: Chan[Any]) -> None:
        """Start a run, unless stop() came first."""
        with self._lock:
            if self._stopped:
                raise StartError(f"{self._name}: stopped while starting")
            self._task = self._launch(events)

    def _serving(self, port: int) -> None:
        """The current run serves on *port*; unless stop() came first."""
        with self._lock:
            if not self._stopped:
                self._port = port

    def _ended(self, end: TaskDone) -> None:
        """The run *end* reports is over: none runs, nor serves, until the next."""
        with self._lock:
            current = self._task is not None and self._task.id == end.task_id
            if current:
                self._task, self._port = None, 0
        if current:  # a stale end, of a run stop() took over, is not this run's
            self._report_end()

    def _watch(self, events: Chan[Any]) -> None:
        """Follow the runs until none will start again; raise the last one's
        failure if no restart was left. A stop ends it at once."""
        try:
            self._follow_runs(events)
        except StoppedError:
            return  # stop(), or the runtime's
        except StartError:
            if not self._stopped:
                raise
            # stop() came as the restart delay ended: no run started

    def _follow_runs(self, events: Chan[Any]) -> None:
        """Wait for each run's end, and start the next as the restarts allow."""
        restarts = 0
        while True:
            end, served = self._until_end(events)
            if end.error is None or self._stopped:
                return
            if served:  # a run that served counts its failures afresh
                restarts = 0
            extra = {"server": self._name, "exception": end.error}
            if not self._restarts.allow(restarts):
                # Logged: after start_subprocess(), no one may wait on it
                self._lg.warning("server failed, no restart left", extra=extra)
                raise end.error
            restarts += 1
            self._lg.warning("server failed, restarting", extra=extra)
            if this_task().stop.wait(self._restarts.delay):
                return
            events = Chan(None)
            self._run(events)

    def _until_end(self, events: Chan[Any]) -> tuple[TaskDone, bool]:
        """Record the port the current run serves on, until it ends; returns
        its end, and whether it served."""
        served = self._port != 0  # the first run's port came to start()
        stop = this_task().stop
        while True:
            event = events.recv(stop=stop)
            if isinstance(event, TaskDone):
                self._ended(event)
                return event, served
            self._serving(event)
            served = True


def _left(deadline: float) -> float:
    """Seconds to *deadline*; 0 once it has passed."""
    return max(0.0, deadline - time.monotonic())


def _end(task: Task, timeout: float) -> None:
    """Stop *task*, killed if still running after *timeout* seconds.

    Raises:
        TimeoutError: If it outlived its kill, and is lost.
    """
    if not task.cancel().join(timeout):
        task.kill().join()  # it ends, or is lost after the runtime's kill_timeout
    if task.lost:
        raise TimeoutError(f"{task.name}: still running after its kill")
