#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: -n 2 -s 0.2
# ci-timeout: 30

"""Fan-out: one async task spawns CPU-bound async tasks, each on a core of its own.

One coroutine runs as a task in a worker process. It spawns ten coroutines
that compute, with the SCHED target, and awaits them: in a worker, SCHED is
the scheduler's, whose default policy gives each task, async ones too, a
worker of its own. A coroutine that computes holds its worker's loop, so ten
packed into one worker would run one after another; spread, ten cores work
at once while the spawner waits. Watch htop while it runs.

    python fanout.py               # 10 tasks, 5 s of CPU each
    python fanout.py -n 24 -s 10   # 24 cores, for longer
    python fanout.py -l trace      # every decision, on runtime/sched

The scheduler is given a worker for each task spawned here, so that no two of
them share one; the spawner, which only waits, shares one of theirs. A function
spawned in a worker is defined at module level, as its worker finds it in this
module by name.
"""

import os
import sys
import time
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import App, AppBuilder
from appinfra.log import Logger
from appinfra.runtime import Factory, SchedulerPolicy, Target, this_task


async def burn(seconds: float) -> int:
    """In a worker, on its loop: spin on the CPU for *seconds* of CPU time,
    never yielding; its pid."""
    end = time.process_time() + seconds
    while time.process_time() < end:
        sum(i * i for i in range(1_000))
    return os.getpid()


async def fan_out(count: int, seconds: float) -> tuple[int, list[int]]:
    """In a worker, on its event loop: spawn *count* burn() tasks on the
    scheduler and await them all; its own pid, and theirs."""
    me = this_task()
    tasks = [me.spawn(burn, seconds, target=Target.SCHED) for _ in range(count)]
    me.lg.info("spawned", extra={"tasks": count, "pid": os.getpid()})
    return os.getpid(), [await t for t in tasks]


def run(lg: Logger, count: int, seconds: float) -> tuple[int, list[int]]:
    """A runtime whose scheduler has a worker per task, and the one task that
    spawns them, given no target: on that scheduler."""
    with Factory(lg).runtime(policy=SchedulerPolicy(max_workers=count)) as rt:
        result: tuple[int, list[int]] = rt.spawn(fan_out, count, seconds).wait()
        return result


class FanOutApp(App):
    """Runs the fan-out, and logs where its tasks ran and what the run took."""

    def add_args(self) -> None:
        super().add_args()
        self.parser.add_argument(
            "-n", "--tasks", type=int, default=10, help="tasks to spawn"
        )
        self.parser.add_argument(
            "-s", "--seconds", type=float, default=5.0, help="CPU seconds per task"
        )

    def _run(self) -> int:
        args = self.args
        assert args is not None  # parsed before _run() is called
        start = time.monotonic()
        spawner, ran_on = run(self.lg, args.tasks, args.seconds)
        elapsed = time.monotonic() - start
        cpu = args.tasks * args.seconds
        self.lg.info(
            "tasks finished",
            extra={
                "here": os.getpid(),
                "spawner": spawner,
                "tasks": len(ran_on),
                "processes": len(set(ran_on)),
                "elapsed": f"{elapsed:.1f}s",
                "cpu": f"{cpu:.0f}s",
                "speedup": f"{cpu / elapsed:.1f}x",
            },
        )
        return 0


def main() -> int:
    app = (
        AppBuilder("fanout")
        .with_main_cls(FanOutApp)
        .with_description("One async task spawns CPU-bound tasks, a core each")
        .cli(log=True)
        .build()
    )
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
