# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check.sh (make check) worker counts: APPINFRA_PYTEST_CHECK_WORKERS for each standalone suite
and APPINFRA_PYTEST_COVERAGE_WORKERS for the coverage run. A fraction below 1 is a share of
the CPUs, at least 2 workers; a whole number is that many workers. make check.ci, whose
stages run one after another, gives each run APPINFRA_PYTEST_WORKERS instead."""

import os
import subprocess
from pathlib import Path

import pytest

from tests.helpers.check_sh import CHECK_SH, MAKE_DIR, fixture_env

_FIXTURE_WORKERS = ("APPINFRA_PYTEST_CHECK_WORKERS", "APPINFRA_PYTEST_COVERAGE_WORKERS")

# Each pytest controller writes its suite and worker count; xdist workers have workerinput
_CONFTEST = '''"""Suites, and the worker count of each pytest run."""

import os

pytest_plugins = ["appinfra.pytest_suites"]


def pytest_configure(config):
    """Record the run's suite and -n."""
    if not hasattr(config, "workerinput"):
        with open(os.environ["WORKERS_LOG"], "a") as log:
            suite = os.environ["_APPINFRA_CHECK_PYTEST_SUITE"]
            log.write(f"{suite} {config.option.numprocesses}\\n")
'''


def _cpus() -> int:
    """What check.sh's nproc counts: the CPUs this process may run on."""
    affinity = getattr(os, "sched_getaffinity", None)
    return len(affinity(0)) if affinity else os.cpu_count() or 8


def _workers(
    project: Path, coverage: str, settings: dict[str, str], check_ci: bool = False
) -> dict[str, int]:
    """Run check.sh, or make check.ci when *check_ci*, over a package and one unit test;
    return each run's worker count by suite."""
    (project / "pkg").mkdir()
    (project / "pkg" / "__init__.py").write_text('"""A package for the check."""\n')
    (project / "tests" / "unit").mkdir(parents=True)
    (project / "tests" / "conftest.py").write_text(_CONFTEST)
    (project / "tests" / "unit" / "test_unit.py").write_text(
        '"""A test."""\n\n\ndef test_plain():\n    """Passes."""\n'
    )
    log = project / "workers.log"
    env = fixture_env(
        project, WORKERS_LOG=str(log), APPINFRA_PYTEST_COVERAGE_THRESHOLD=coverage
    )
    # The counts under test: not the fixture's, nor a thread limit nproc would read
    for name in (*_FIXTURE_WORKERS, "OMP_NUM_THREADS", "OMP_THREAD_LIMIT"):
        env.pop(name, None)
    env |= settings
    command = ["bash", str(CHECK_SH)]
    if check_ci:
        (project / "Makefile").write_text(
            f"include {MAKE_DIR / 'Makefile.config'}\ninclude {MAKE_DIR / 'Makefile.dev'}\n"
        )
        command = ["make", "--no-print-directory", "check.ci"]
    result = subprocess.run(
        command,
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    runs = (line.split() for line in log.read_text().splitlines())
    return {suite: int(n) for suite, n in runs}


def test_a_standalone_suite_takes_check_workers(tmp_path: Path) -> None:
    settings = {"APPINFRA_PYTEST_CHECK_WORKERS": "3"}
    assert _workers(tmp_path, "0", settings)["unit"] == 3


def test_the_coverage_run_takes_its_default_share(tmp_path: Path) -> None:
    assert _workers(tmp_path, "1", {})["cov"] == max(2, _cpus() // 2)


def test_check_ci_gives_the_runs_the_pytest_workers(tmp_path: Path) -> None:
    settings = {"APPINFRA_PYTEST_WORKERS": "3"}
    assert _workers(tmp_path, "1", settings, check_ci=True) == {"cov": 3}


def test_an_invalid_share_stops_check_sh(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="is not a worker share"):
        _workers(tmp_path, "0", {"APPINFRA_PYTEST_CHECK_WORKERS": "1.5"})
