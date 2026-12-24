#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-timeout: 30

"""A service that runs jobs as tasks, and handles those that go wrong.

A Services restarts a service whose own run() failed. It does not watch the
tasks a service spawns: only the service knows what each is worth. So it

- spawns them in a Scope of its own, which ends them with the service,
- takes how each ended from one done channel, where a failure is a value, and
  not from wait(), which raises it in run(),
- decides per end: go on, try again or give up.

What it lets out of run() is its own failure, for its RestartPolicy to handle.

Here Backup runs a job per database table, each with 0.5 s to end:

    users    ends with a result
    orders   is locked at first, and is tried again
    events   fails each time, and is given up after the third
    images   ignores its stop and is lost: its thread runs on, so no second
             one is started beside it

    python service_jobs.py
"""

import sys
import time
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.log import LogConfig, Logger, LoggerFactory
from appinfra.runtime import (
    Chan,
    Runtime,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskLostError,
    this_task,
)
from appinfra.service import Config, RestartPolicy, Service, Services

TRIES = 3  # per table
LIMIT = 0.5  # seconds a job has until it is cancelled


def copy(table: str, attempt: int) -> int:
    """Back up *table*, as it were: how many rows."""
    if table == "images":
        time.sleep(5.0)  # never looks at its stop
    if table == "orders" and attempt == 1:
        raise OSError(f"{table}: locked")
    if table == "events":
        raise OSError(f"{table}: unreadable")
    return 100


async def expire(job: Task) -> None:
    """Cancel *job* once its time is up, and have it killed 0.2 s later."""
    if not await job.ajoin(LIMIT):
        job.cancel(0.2)


class Backup(Service):
    """Runs a job per table, and runs on however they end, until stopped."""

    default_target = Target.LOCAL

    def __init__(self, lg: Logger, tables: list[str], settled: Chan[str]) -> None:
        self._lg, self._tables, self._settled = lg, tables, settled

    @property
    def name(self) -> str:
        """The service's name."""
        return "backup"

    def setup(self) -> None:
        """Start with no job: a restart runs the same object again."""
        self._ends = Chan[TaskDone](None)
        self._running: dict[int, tuple[str, int]] = {}  # table, attempt by task id

    def run(self) -> None:
        """Start a job per table, then handle each end until stopped."""
        with Scope(this_task()) as jobs:
            for table in self._tables:
                self._start(jobs, table, attempt=1)
            while True:  # until stopped: recv() raises StoppedError then
                self._handle(jobs, self._ends.recv(stop=self.stopping))

    def _start(self, jobs: Scope, table: str, attempt: int) -> None:
        """Run *table*'s job, to be cancelled once its time is up."""
        job = jobs.spawn(copy, table, attempt, name=table, done=self._ends)
        self._running[job.id] = table, attempt
        jobs.spawn(expire, job)

    def _handle(self, jobs: Scope, end: TaskDone) -> None:
        """Decide what the end of one job means for its table."""
        if end.overdue is not None:  # the second end of a lost one: it returned
            self._lg.info("lost job ended", extra={"table": end.name})
            return
        table, attempt = self._running.pop(end.task_id)
        extra = {"table": table, "attempt": attempt}
        if end.error is None:
            self._lg.info("job done", extra={**extra, "rows": end.result})
        elif isinstance(end.error, TaskLostError):
            self._lg.warning("job lost, not tried again", extra=extra)
        elif isinstance(end.error, StoppedError):
            self._lg.warning("job out of time", extra=extra)
        elif attempt < TRIES:
            error = str(end.error)
            self._lg.warning(
                "job failed, trying again", extra={**extra, "error": error}
            )
            self._start(jobs, table, attempt + 1)
            return
        else:
            self._lg.warning("job given up", extra={**extra, "exception": end.error})
        self._settled.send(table)


def main() -> int:
    """Run the service until each table is settled, then stop it."""
    lg = LoggerFactory.create_root(LogConfig.from_params(level="info"))
    tables, settled = ["users", "orders", "events", "images"], Chan[str](None)
    with Runtime(lg) as rt:
        services = Services.start(rt, Config())
        backup = Backup(lg, tables, settled)
        task = services.spawn(backup, restart=RestartPolicy())
        for _ in tables:
            settled.recv(timeout=10.0)
        # Its first run's task still: it was never restarted
        lg.info("all tables settled", extra={"backup": task.state.value})
    return 0


if __name__ == "__main__":
    sys.exit(main())
