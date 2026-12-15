# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Settings and a runner for tests that run check.sh (make check) over a fixture project."""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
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
    return subprocess.run(
        ["bash", str(CHECK_SH), *args],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
