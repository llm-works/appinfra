# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Settings and a runner for tests that run check.sh (make check) over a fixture project."""

import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# How long a script's run may take before it and the pytest runs it started are killed
_TIMEOUT_S = 300
CHECK_SH = REPO / "appinfra" / "scripts" / "check.sh"
MAKE_DIR = REPO / "appinfra" / "scripts" / "make"

# What a surrounding make check exports: it must not reach the fixture project's run
_OUTER = ("INFRA_", "APPINFRA_", "_APPINFRA_", "MAKE", "PYTEST_")

FIXTURE_ENV = {
    # One pytest worker per run. check.sh sizes its pools from the CPU count, and a fixture
    # project holds a test or two: the other workers would only start and import, several
    # times over while these tests run side by side in make check's own coverage run.
    "APPINFRA_PYTEST_CHECK_WORKERS": "1",
    "APPINFRA_PYTEST_COVERAGE_WORKERS": "1",
    # A fixture's logs are gone with its tmp dir: a failed check prints its cause, so a test
    # that fails on it shows why
    "APPINFRA_DEV_CHECK_INLINE_FAILURES": "true",
}


def fixture_env(project: Path, **settings: str) -> dict[str, str]:
    """The environment of a run over *project*, a package named pkg, with *settings* last.

    Docstring and coverage thresholds are 0: a fixture project tests check.sh, not itself.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(_OUTER)}
    return (
        env
        | FIXTURE_ENV
        | {
            "PYTHON": sys.executable,
            "PYTHONPATH": str(REPO),
            "APPINFRA_DEV_PROJECT_ROOT": str(project),
            "APPINFRA_DEV_PKG_NAME": "pkg",
            "APPINFRA_DEV_DOCSTRING_THRESHOLD": "0",
            "APPINFRA_PYTEST_COVERAGE_THRESHOLD": "0",
        }
        | settings
    )


def run_check(
    project: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    """Run check.sh with *args* over *project*, in *env*; its output captured."""
    return run_script(CHECK_SH, project, env, *args)


def run_script(
    script: Path, project: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    """Run the bash *script* with *args* over *project*, in *env*; its output captured."""
    return run_command(["bash", str(script), *args], project, env)


def run_command(
    cmd: list[str], project: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run *cmd* in *project*, in *env*; its output captured, it and its children killed on
    a timeout or an interrupt."""
    with subprocess.Popen(
        cmd,
        cwd=project,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=_TIMEOUT_S)
        except BaseException:
            # Its own session, which no Ctrl-C reaches: on a timeout or an interrupt, the
            # pytest runs it started go with it
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
