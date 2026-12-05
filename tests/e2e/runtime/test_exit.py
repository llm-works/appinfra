# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A runtime left running is shut down at interpreter exit: its tasks in child
processes too, a Scheduler's workers among them."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

# Seconds the script may take to start a child, see its task run, and exit;
# reached only if the exit hangs
DUE = 60

SCRIPT = """
import sys
from appinfra.runtime import Chan, Runtime, Scheduler
from tests.e2e.runtime.jobs import parked
from tests.helpers.lg import quiet_lg

rt = Runtime(quiet_lg())
rt.start()
started = Chan(None)
if sys.argv[1] == "process":
    rt.spawn(parked, started, process=True)
else:
    Scheduler(rt).spawn(parked, started)
started.recv(60)
print("running", flush=True)
"""


@pytest.mark.parametrize("kind", ["process", "scheduler"])
def test_a_task_in_a_child_process_is_stopped_at_exit(kind: str) -> None:
    """The script ends with its task running and no shutdown: it exits, and
    the task saw its stop."""
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, kind],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=DUE,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["running", "stopped"]
