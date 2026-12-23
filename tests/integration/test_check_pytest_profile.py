# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""profile_report.py running pytest with check_pytest/pytest_profile.py and pytest_gc_freeze.py
loaded (make test.profile)."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "appinfra" / "scripts"

_TESTS = """
import gc
import os

def test_crashes():
    os._exit(1)  # kills its xdist worker: xdist reports the test failed, with no teardown

def test_passes():
    pass

def test_fails():
    assert False

def test_frozen():
    # gc.get_objects() leaves out frozen objects; this function was made before collection
    # ended. gc.get_freeze_count() would not tell: some Python builds freeze at start-up.
    assert all(obj is not test_frozen for obj in gc.get_objects())
"""

_CONFTEST = """
import gc
import pytest

RESULTS = []

def pytest_runtest_logreport(report):
    RESULTS.append(report)

@pytest.hookimpl(wrapper=True)  # as pytest-cov's, which makes its report here
def pytest_runtestloop(session):
    result = yield
    if not hasattr(session.config, "workerinput"):
        frozen = all(obj is not RESULTS for obj in gc.get_objects())
        session.config.get_terminal_writer().line(f"\\nresults frozen: {frozen}")
    return result
"""


def test_profiles_a_run_on_workers(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH", f"{SCRIPTS / 'check_pytest'}{os.pathsep}{pythonpath or ''}"
    )
    pytester.makepyfile(test_inner=_TESTS)
    pytester.makeconftest(_CONFTEST)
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
    # A session of its own: on a hang, pytest and its workers are killed with it
    proc = subprocess.Popen(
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
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        pytest.fail(f"profile_report.py still running after 120s:\n{stdout}{stderr}")
    except BaseException:
        # Its own session, which no Ctrl-C reaches: on an interrupt, pytest goes with it
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    assert proc.returncode == 1, stderr  # pytest's status: tests failed
    assert "2 failed, 2 passed" in stdout.splitlines()[0]  # test_frozen passed
    assert "  tests      4       2 failed\n" in stdout
    assert "results frozen: True" in (out / "pytest.log").read_text()
    assert "\033[" not in stdout  # not a terminal: no colors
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
    assert {e["worker"] for e in events if e["event"] == "collected"} >= {"gw0", "gw1"}
    # the crashed test's span ends when xdist reports the crash, not at the epoch
    (crashed,) = [e for e in events if e.get("nodeid") == "test_inner.py::test_crashes"]
    assert crashed["outcome"] == "failed"
    assert 0 < crashed["start"] <= crashed["stop"]
