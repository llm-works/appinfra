# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check.sh (make check) loads check_pytest/pytest_gc_freeze.py into every test run but the
performance one, whose timings a changed heap would disturb."""

import subprocess
from pathlib import Path

from tests.helpers.check_sh import CHECK_SH, fixture_env

# Each pytest controller writes its suite and whether the freeze plugin is loaded
_CONFTEST = '''"""Suites, and whether each pytest run loads the freeze plugin."""

import os

pytest_plugins = ["appinfra.pytest_suites"]


def pytest_configure(config):
    """Record the run's suite and the plugin."""
    if not hasattr(config, "workerinput"):
        frozen = config.pluginmanager.has_plugin("pytest_gc_freeze")
        with open(os.environ["FREEZE_LOG"], "a") as log:
            log.write(f"{os.environ['_APPINFRA_CHECK_PYTEST_SUITE']} {frozen}\\n")
'''

_TEST = '"""A test."""\n\n\ndef test_plain():\n    """Passes."""\n'


def test_every_run_but_performance_freezes(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text('"""A package for the check."""\n')
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(_CONFTEST)
    for suite in ("unit", "e2e", "performance"):
        (tmp_path / "tests" / suite).mkdir()
        (tmp_path / "tests" / suite / f"test_{suite}.py").write_text(_TEST)
    log = tmp_path / "freeze.log"
    # Coverage on, over its default marker (unit): the coverage run, e2e on its own, and perf
    env = fixture_env(
        tmp_path, FREEZE_LOG=str(log), APPINFRA_PYTEST_COVERAGE_THRESHOLD="1"
    )
    result = subprocess.run(
        ["bash", str(CHECK_SH)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    runs = dict(line.split() for line in log.read_text().splitlines())
    assert runs == {"cov": "True", "e2e": "True", "perf": "False"}
