#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

# ci-run: -s 0.3
# ci-timeout: 30

"""Scheduler kinds: its own task on the runtime's loop, a thread, or a process.

A Scheduler is a task that hands tasks to its workers and takes their ends.
By default that task is a coroutine on the runtime's loop, so whatever holds
the loop holds the scheduler too. With kind=TaskKind.THREAD it runs on a
thread of its own, with kind=TaskKind.PROCESS in a process of its own.

The script runs the same four tasks on a scheduler of each kind, while a
coroutine blocks the loop for a while: on the loop the tasks end once the loop
is free again, on a thread or in a process they end at once.

    python scheduler_kinds.py           # the loop held for 1 s
    python scheduler_kinds.py -s 3      # held for 3 s
    python scheduler_kinds.py -l trace  # every decision, on sched-<kind>
"""

import sys
import threading
import time
from pathlib import Path

# Allow running from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from appinfra.app import App, AppBuilder
from appinfra.log import Logger
from appinfra.runtime import Runtime, Scheduler, SchedulerPolicy, TaskKind


def square(n: int) -> int:
    """In a worker: the task's whole work."""
    return n * n


async def hold_the_loop(holding: threading.Event, seconds: float) -> None:
    """Block the runtime's loop for *seconds*: what a coroutine must not do,
    and what one slow call in it does."""
    holding.set()
    time.sleep(seconds)


def run_on(rt: Runtime, kind: TaskKind, held: float) -> tuple[list[int], float]:
    """Run four tasks on a scheduler of *kind* while the loop is held for
    *held* seconds; their results, and the seconds they took."""
    name = f"sched-{kind.name.lower()}"
    # A worker per task: the four run at once
    sched = Scheduler(rt, SchedulerPolicy(max_workers=4), name=name, kind=kind)
    sched.spawn(square, 0).wait()  # its first worker is up: not what is timed
    holding = threading.Event()
    holder = rt.spawn(hold_the_loop, holding, held)
    holding.wait()
    start = time.monotonic()
    results = [task.wait() for task in [sched.spawn(square, n) for n in range(4)]]
    elapsed = time.monotonic() - start
    holder.wait()
    sched.cancel().wait()  # returns once its workers have ended
    return results, elapsed


def run(lg: Logger, held: float) -> None:
    """A scheduler of each kind in turn, on one runtime of no scheduler of its
    own: a task given no target runs on its loop."""
    with Runtime(lg) as rt:
        for kind in TaskKind:
            results, elapsed = run_on(rt, kind, held)
            lg.info(
                "tasks done",
                extra={
                    "kind": kind.name.lower(),
                    "loop_held": f"{held:.1f}s",
                    "took": f"{elapsed * 1000:.0f}ms",
                    "results": results,
                },
            )


class KindsApp(App):
    """Runs the tasks on each kind, and logs what each run took."""

    def add_args(self) -> None:
        super().add_args()
        self.parser.add_argument(
            "-s", "--seconds", type=float, default=1.0, help="seconds the loop is held"
        )

    def _run(self) -> int:
        args = self.args
        assert args is not None  # parsed before _run() is called
        run(self.lg, args.seconds)
        return 0


def main() -> int:
    app = (
        AppBuilder("scheduler-kinds")
        .with_main_cls(KindsApp)
        .with_description(
            "A Scheduler on the runtime's loop, or on a thread of its own"
        )
        .cli(log=True)
        .build()
    )
    return app.main()


if __name__ == "__main__":
    sys.exit(main())
