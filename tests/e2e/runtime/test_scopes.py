# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scope holds what its tasks spawn wherever it is made and they run: made at
each place up to two tasks deep, with each pair of targets, nesting and ending,
in a program of its own on each Scheduler (scopes.py)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]

# Seconds a program may take; reached only if it hangs
DUE = 120

# 12 places, 9 pairs of targets, the sibling in a scope of the member's or not,
# 4 endings: half on each Scheduler
CASES = 12 * 9 * 2 * 4 // 2


def scopes_on(scheduler: str) -> dict[str, Any]:
    """Run the program on *scheduler*; what it printed."""
    # A process group of its own, its children in it: on a hang, all go
    script = subprocess.Popen(
        [sys.executable, "-m", "tests.e2e.runtime.scopes", scheduler],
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
        _, stderr = script.communicate(timeout=10)
        pytest.fail(f"the program did not end in {DUE} s:\n{stderr}")
    assert script.returncode == 0, stderr
    found: dict[str, Any] = json.loads(stdout.splitlines()[-1])
    return found


@pytest.mark.parametrize("scheduler", ["one-worker", "two-workers"])
def test_a_scope_holds_what_its_tasks_spawn_wherever_it_is_made(scheduler: str) -> None:
    found = scopes_on(scheduler)
    assert found["wrong"] == []
    assert found["made"] == CASES
