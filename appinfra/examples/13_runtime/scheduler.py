#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: -n 4 -s 0.2
# ci-timeout: 30

"""Scheduler: CPU-bound tasks in worker processes, one core each.

Every task burns CPU in pure Python, which a thread could not spread past one
core: each worker process has a GIL of its own. The scheduler starts a worker
per task waiting, up to every core but one, and the process running this
script only coordinates. Watch htop while it runs: every core but one is busy.

    python scheduler.py               # a task per core but one, 3 s each
    python scheduler.py -n 64 -s 1    # more tasks than slots: a pool holds them
    python scheduler.py -l trace      # every decision, on runtime/sched

A function spawned on a scheduler is defined at module level, as a worker
finds it in this module by name, and its arguments are small: a task loads
what it works on where it runs.
"""

import os
import sys
import time
from collections import Counter
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import App, AppBuilder
from appinfra.log import Logger
from appinfra.runtime import Factory, Pool, Scheduler, SchedulerPolicy


def burn(seconds: float) -> tuple[int, int]:
    """In a worker: spin on the CPU for *seconds* of CPU time; its pid and the
    rounds it made."""
    rounds = 0
    end = time.process_time() + seconds
    while time.process_time() < end:
        rounds += sum(i * i for i in range(1_000)) & 1
        rounds += 1
    return os.getpid(), rounds


def run(lg: Logger, count: int, seconds: float) -> list[tuple[int, int]]:
    """The whole stack: a runtime from the factory, which logs as runtime; a
    scheduler on it, logging as runtime/sched, its workers as
    runtime/worker-<id>; every task spawned through a pool of as many slots
    as the scheduler has, then each waited for. A worker starts per task
    waiting, up to every core but one."""
    with Factory(lg).create() as rt:
        policy = SchedulerPolicy()
        pool = Pool(Scheduler(rt, policy), policy.max_workers * policy.sync_slots)
        tasks = [pool.spawn(burn, seconds) for _ in range(count)]
        return [t.wait() for t in tasks]


class SchedulerApp(App):
    """Runs the tasks, and logs what the run took."""

    def add_args(self) -> None:
        super().add_args()
        # One task per worker the default policy runs at once
        self.parser.add_argument(
            "-n",
            "--tasks",
            type=int,
            default=SchedulerPolicy().max_workers,
            help="tasks to run",
        )
        self.parser.add_argument(
            "-s", "--seconds", type=float, default=3.0, help="CPU seconds per task"
        )

    def _run(self) -> int:
        args = self.args
        assert args is not None  # parsed before _run() is called
        start = time.monotonic()
        ends = run(self.lg, args.tasks, args.seconds)
        elapsed = time.monotonic() - start
        cpu = args.tasks * args.seconds
        self.lg.info(
            "done",
            extra={
                "tasks": args.tasks,
                "workers": len(Counter(pid for pid, _ in ends)),
                "elapsed": f"{elapsed:.1f}s",
                "cpu": f"{cpu:.0f}s",
                "speedup": f"{cpu / elapsed:.1f}x",
            },
        )
        return 0


def main() -> int:
    app = (
        AppBuilder("scheduler")
        .with_main_cls(SchedulerApp)
        .with_description("CPU-bound tasks in worker processes, one core each")
        .cli(log=True)
        .build()
    )
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
