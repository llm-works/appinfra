# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A runtime left running is shut down at interpreter exit: its tasks in child
processes too, a Scheduler's workers among them."""

from __future__ import annotations

import os
import signal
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
from appinfra.runtime import Chan, Runtime, Scheduler, Target
from tests.e2e.runtime.jobs import parked
from tests.helpers.lg import quiet_lg

rt = Runtime(quiet_lg())
rt.start()
started = Chan(None)
if sys.argv[1] == "process":
    rt.spawn(parked, started, target=Target.ISOLATED)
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
    # A session of its own: on a hang, its children go with it
    script = subprocess.Popen(
        [sys.executable, "-c", SCRIPT, kind],
        cwd=REPO,
        env=env,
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
        pytest.fail(f"the script did not exit in {DUE} s:\n{stderr}")
    assert script.returncode == 0, stderr
    assert stdout.split() == ["running", "stopped"]
