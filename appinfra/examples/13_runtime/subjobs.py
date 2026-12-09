#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: -n 2 -s 0.2
# ci-timeout: 30

"""Sub-jobs: one async job spawns CPU-bound jobs, each on a core of its own.

One coroutine runs as a job in a worker process. It spawns ten plain
functions with the GLOBAL target and awaits them: each is a job of the same
scheduler, placed on a worker of its own, so ten cores work at once while the
coroutine waits. Watch htop while it runs.

    python subjobs.py               # 10 sub-jobs, 5 s of CPU each
    python subjobs.py -n 24 -s 10   # 24 cores, for longer
    python subjobs.py -l trace      # every decision, on runtime/sched

The scheduler takes as many jobs as it has slots for and refuses one more, so
it is given a worker per sub-job here. A function a job spawns is defined at
module level, as its worker finds it in this module by name.
"""

import os
import sys
import time
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import App, AppBuilder
from appinfra.log import Logger
from appinfra.runtime import Factory, Scheduler, SchedulerPolicy, Target, this_task


def burn(seconds: float) -> int:
    """In a worker: spin on the CPU for *seconds* of CPU time; its pid."""
    end = time.process_time() + seconds
    while time.process_time() < end:
        sum(i * i for i in range(1_000))
    return os.getpid()


async def split(count: int, seconds: float) -> tuple[int, list[int]]:
    """In a worker, on its event loop: spawn *count* burn() jobs through the
    scheduler and await them all; its own pid, and theirs."""
    me = this_task()
    subs = [me.spawn(burn, seconds, target=Target.GLOBAL) for _ in range(count)]
    me.lg.info("spawned", extra={"sub_jobs": count, "pid": os.getpid()})
    return os.getpid(), [await sub for sub in subs]


def run(lg: Logger, count: int, seconds: float) -> tuple[int, list[int]]:
    """A runtime, a scheduler with a sync slot per sub-job, and the one job
    that spawns them."""
    with Factory(lg).create() as rt:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=count))
        result: tuple[int, list[int]] = sched.spawn(split, count, seconds).wait()
        return result


class SubJobsApp(App):
    """Runs the job, and logs where its sub-jobs ran and what the run took."""

    def add_args(self) -> None:
        super().add_args()
        self.parser.add_argument(
            "-n", "--sub-jobs", type=int, default=10, help="sub-jobs to spawn"
        )
        self.parser.add_argument(
            "-s", "--seconds", type=float, default=5.0, help="CPU seconds per sub-job"
        )

    def _run(self) -> int:
        args = self.args
        assert args is not None  # parsed before _run() is called
        start = time.monotonic()
        parent, subs = run(self.lg, args.sub_jobs, args.seconds)
        elapsed = time.monotonic() - start
        cpu = args.sub_jobs * args.seconds
        self.lg.info(
            "done",
            extra={
                "here": os.getpid(),
                "parent": parent,
                "sub_jobs": len(subs),
                "processes": len(set(subs)),
                "elapsed": f"{elapsed:.1f}s",
                "cpu": f"{cpu:.0f}s",
                "speedup": f"{cpu / elapsed:.1f}x",
            },
        )
        return 0


def main() -> int:
    app = (
        AppBuilder("subjobs")
        .with_main_cls(SubJobsApp)
        .with_description("One async job spawns CPU-bound jobs, a core each")
        .cli(log=True)
        .build()
    )
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
