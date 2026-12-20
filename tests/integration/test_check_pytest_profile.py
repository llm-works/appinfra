# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""profile_report.py running pytest with check_pytest/pytest_profile.py and pytest_gc_freeze.py
loaded (make test.profile)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "appinfra" / "scripts"

_TESTS = """
import gc

def test_passes():
    pass

def test_fails():
    assert False

def test_frozen():
    # gc.get_objects() leaves out frozen objects; this function was made before collection
    # ended. gc.get_freeze_count() would not tell: some Python builds freeze at start-up.
    assert all(obj is not test_frozen for obj in gc.get_objects())
"""


def test_profiles_a_run_on_workers(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH", f"{SCRIPTS / 'check_pytest'}{os.pathsep}{pythonpath or ''}"
    )
    pytester.makepyfile(test_inner=_TESTS)
    out = pytester.path / "profile"
    pytest_cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "pytest_profile",
        "-p",
        "pytest_gc_freeze",
    ]
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "profile_report.py"),
            "--dir",
            str(out),
            "--",
            *pytest_cmd,
            "-n",
            "2",
            "-p",
            "no:cacheprovider",
            "-q",
        ],
        cwd=pytester.path,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 1, result.stderr  # pytest's status: test_fails failed
    assert "1 failed, 2 passed" in result.stdout.splitlines()[0]  # test_frozen passed
    assert "  tests      3       1 failed\n  workers    2\n" in result.stdout
    assert "\033[" not in result.stdout  # not a terminal: no colors
    events = [
        json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()
    ]
    marks = [e["event"] for e in events if e["event"] not in ("collected", "test")]
    assert marks == [
        "configured",
        "loop_end",
        "runtestloop_end",
        "session_end",
        "unconfigured",
    ]
    assert {e["worker"] for e in events if e["event"] == "collected"} == {"gw0", "gw1"}
