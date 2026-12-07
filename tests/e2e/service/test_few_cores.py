# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services on a Scheduler with its default policy, in a process allowed two
cores: one worker, so one thread service at a time, async ones beside it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

# Seconds the script may take; reached only if a service never starts
DUE = 120

# Narrows itself to two cores before appinfra is imported, as the default
# policy counts the cores then. A second thread service waits for the one
# worker until the first has stopped
SCRIPT = """
import os

os.sched_setaffinity(0, set(sorted(os.sched_getaffinity(0))[:2]))

from appinfra.runtime import Runtime, Scheduler, SchedulerPolicy
from appinfra.service import NotStartedError, Services, WorkerHooks
from tests.helpers.lg import quiet_lg
from tests.helpers.service.probes import AsyncProbe, Probe

if __name__ == "__main__":
    print(f"workers {SchedulerPolicy().max_workers}", flush=True)
    lg = quiet_lg()
    with Runtime(lg) as rt:
        on = Scheduler(rt, hooks=WorkerHooks())
        with Services(lg, rt, on=on, stop_timeout=30.0) as services:
            api = services.spawn(Probe(lg, "api", park=True, deps=("db", "cache")))
            db = services.spawn(AsyncProbe(lg, "db", park=True))
            cache = services.spawn(AsyncProbe(lg, "cache", park=True))
            services.healthy(api, db, cache, timeout=60.0)
            print("three run", flush=True)
            late = services.spawn(Probe(lg, "late", park=True))
            try:
                late.healthy(timeout=0)
            except NotStartedError:
                print("late waits for the worker", flush=True)
            api.stop(30.0)
            print(f"late {late.healthy(60.0).value}", flush=True)
    print(f"closed, late {late.state.value}", flush=True)
"""


@pytest.mark.skipif(
    not hasattr(os, "sched_setaffinity"), reason="needs sched_setaffinity (Linux)"
)
def test_services_run_on_the_one_worker_of_a_two_core_machine() -> None:
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=DUE,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "workers 1",
        "three run",
        "late waits for the worker",
        "late running",
        "closed, late stopped",
    ], result.stdout
