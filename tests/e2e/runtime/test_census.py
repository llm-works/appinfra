# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a runtime runs for its units, counted exactly in a process of its own:
N units run N times what one runs, plus what the runtime runs whatever their
number. A thread or a coroutine added for each unit fails here, whatever its
size."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]

# Seconds a census may take; reached only if it hangs
DUE = 120

IO, LOOP, LOG = "appinfra-rt-io", "appinfra-rt-loop", "appinfra-rt-log"
CALL = "appinfra-rt-call"  # a thread a plain call runs on
TASK = "task"  # a sync task's own thread


@dataclass(frozen=True)
class Runs:
    """What units of a kind run in their runtime's process."""

    # Threads whatever the number of units, by name: the main one apart
    threads: tuple[str, ...]
    # What each unit adds: threads by name, coroutines by function, and
    # whether an asyncio task
    each_thread: tuple[str, ...] = ()
    each_coroutine: tuple[str, ...] = ()
    each_task: int = 0
    # Units run first, then more: few where each is a process
    sizes: tuple[int, int] = (100, 100)
    # Processes the units run in, at each size
    children: tuple[int, int] = (0, 0)

    def at(self, units: int) -> dict[str, Any]:
        """The snapshot with *units* running."""
        each = Counter(self.each_thread)
        return {
            "threads": Counter(self.threads)
            + Counter({name: n * units for name, n in each.items()}),
            "coroutines": dict.fromkeys(self.each_coroutine, units) if units else {},
            "tasks": self.each_task * units,
        }


# An async unit parks its own coroutines (its function, and the wait it parks
# in) and no other. A plain call adds the one coroutine that waits for it, and
# the thread it runs on; a sync service, the lifecycle's two besides
KINDS = {
    "async-task": Runs(
        (IO, LOOP), each_coroutine=("parked_async", "Event.wait"), each_task=1
    ),
    "sync-task": Runs((IO,), each_thread=(TASK,)),
    "async-call": Runs(
        (IO, LOOP),
        each_coroutine=("in_async_call", "parked_async", "Event.wait"),
        each_task=1,
    ),
    "plain-call": Runs(
        (IO, LOOP),
        each_thread=(CALL,),
        each_coroutine=("in_plain_call", "_to_end"),
        each_task=1,
    ),
    "held-call": Runs(
        (IO, LOOP),
        each_thread=(CALL,),
        each_coroutine=("in_held_call", "_to_end"),
        each_task=1,
    ),
    # A @sync_lane task holds its thread while it runs, in a call or not
    "held-task": Runs(
        (IO, LOOP),
        each_thread=(CALL,),
        each_coroutine=("held_parked", "parked_async", "Event.wait"),
        each_task=1,
    ),
    # A call run to its end through a cancel: a task of its own, and the one
    # coroutine that waits for it; the stop's wait is the called function's
    "uninterrupted-call": Runs(
        (IO, LOOP),
        each_coroutine=(
            "in_uninterrupted_call",
            "_to_end",
            "until_stopped",
            "StopSignal.stopped",
            "Latest.awaited",
            "apark",
        ),
        each_task=2,
    ),
    "async-service": Runs(
        (IO, LOOP, "task-services"),
        each_coroutine=("run", "Logging.run", "Event.wait"),
        each_task=1,
    ),
    "sync-service": Runs(
        (IO, LOOP, "task-services"),
        each_thread=(CALL,),
        each_coroutine=("run_on_sync_lane", "run", "_to_end"),
        each_task=1,
    ),
    # In processes of their own: nothing more in the runtime's, and one log
    # thread for the records of them all
    "isolated": Runs((IO, LOG), sizes=(2, 2), children=(2, 4)),
    # On a Scheduler of two worker processes, whatever the number of tasks
    "scheduled": Runs((IO, LOG, "task-sched-stub"), sizes=(4, 4), children=(2, 2)),
}


@dataclass(frozen=True)
class Adds:
    """What a unit of a kind adds to what a Scheduler's worker runs."""

    thread: tuple[str, ...] = ()
    coroutine: tuple[str, ...] = ()
    # The coroutines it ends: those of an idle runner's wait for a job
    ends: tuple[str, ...] = ()
    tasks: int = 1

    def times(self, units: int) -> dict[str, Any]:
        """What *units* add, as _added() gives it."""
        coroutines = Counter(self.coroutine)
        coroutines.subtract(self.ends)
        return {
            "threads": {name: n * units for name, n in Counter(self.thread).items()},
            "coroutines": {name: n * units for name, n in coroutines.items()},
            "tasks": self.tasks * units,
        }


# A worker's own coroutines for each job: one that runs it, and its wait for
# the job's task to end. A runner, which waits for a job before, or a follower
# of a job on the sync lane makes them
RUN = ("_run_job", "_outcome_of", "Ending.await_", "Ending._until_ended", "_until")
FOLLOWED = ("_SyncJobs._follow", *RUN)
RUNNER_WAIT = ("_ChanProxy.arecv", "Endpoint.acall", "apark")

# Counted in the worker they run in: besides RUN or FOLLOWED, what the same
# units of KINDS run on the runtime's own loop, and the same threads
WORKER_KINDS = {
    "worker-async-task": Adds(
        coroutine=("parked_async", "Event.wait", *RUN), ends=RUNNER_WAIT
    ),
    "worker-held-call": Adds(
        thread=(CALL,), coroutine=("in_held_call", "_to_end", *FOLLOWED), tasks=2
    ),
    "worker-async-service": Adds(
        coroutine=("run", "Logging.run", "Event.wait", *RUN), ends=RUNNER_WAIT
    ),
    "worker-sync-service": Adds(
        thread=(CALL,),
        coroutine=("run_on_sync_lane", "run", "_to_end", *FOLLOWED),
        tasks=2,
    ),
}


def _added(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """What snapshot *after* has beyond *before*; less, where negative."""
    found: dict[str, Any] = {"tasks": after["tasks"] - before["tasks"]}
    for key in ("threads", "coroutines"):
        more = Counter(after[key])
        more.subtract(before[key])
        found[key] = {name: n for name, n in more.items() if n}
    return found


def census(kind: str, first: int, more: int) -> dict[str, Any]:
    """Run the census of *kind* as a process of its own; what it printed."""
    command = [sys.executable, "-m", "tests.e2e.runtime.census", kind]
    # A session of its own: on a hang, its children go with it
    script = subprocess.Popen(
        [*command, str(first), str(more)],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = script.communicate(timeout=DUE)
    except subprocess.TimeoutExpired:
        os.killpg(script.pid, signal.SIGKILL)
        _, stderr = script.communicate()
        pytest.fail(f"the census did not end in {DUE} s:\n{stderr}")
    assert script.returncode == 0, stderr
    found: dict[str, Any] = json.loads(stdout.splitlines()[-1])
    return found


@pytest.mark.parametrize("kind", KINDS)
def test_units_run_what_each_runs_and_no_more(kind: str) -> None:
    runs = KINDS[kind]
    first, more = runs.sizes
    found = census(kind, first, more)
    _, at_first, at_both, stopped = found["snapshots"]
    assert at_first == runs.at(first)
    assert at_both == runs.at(first + more)
    assert found["children"] == list(runs.children)
    # Stopped, the units leave nothing but the threads their plain calls ran
    # on, which stay a while for the next call
    assert stopped["threads"].pop(CALL, 0) <= first + more
    assert stopped == runs.at(0)


@pytest.mark.parametrize("kind", WORKER_KINDS)
def test_units_on_a_scheduler_add_what_each_runs_to_their_worker(kind: str) -> None:
    adds, units = WORKER_KINDS[kind], 100
    none, at_first, at_both, stopped = census(kind, units, units)["snapshots"]
    assert _added(none, at_first) == adds.times(units)
    assert _added(none, at_both) == adds.times(2 * units)
    # Stopped, they leave the threads of their plain calls alone, as in KINDS
    assert stopped["threads"].pop(CALL, 0) <= 2 * units
    assert _added(none, stopped) == Adds(tasks=0).times(0)
