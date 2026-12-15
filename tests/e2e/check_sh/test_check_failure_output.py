# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check.sh (make check) without a terminal: a failed check's cause is in the output, not
only in its kept log, which a reader of a CI log or a captured run may not reach."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers.check_sh import FIXTURE_WORKERS

REPO = Path(__file__).resolve().parents[3]
CHECK_SH = REPO / "appinfra" / "scripts" / "check.sh"

_CONFTEST = 'pytest_plugins = ["appinfra.pytest_suites"]\n'
_FAILING = 'def test_fails():\n    raise AssertionError("boom in the test")\n'
_BROKEN_IMPORT = 'raise RuntimeError("boom at import")\n'


def _check(project: Path, test: str) -> subprocess.CompletedProcess[str]:
    """Run check.sh, in its display mode, over a package and one unit test file.

    The environment drops the settings a surrounding make check exports.
    """
    files = {
        "pkg/__init__.py": '"""A package for the check."""\n',
        "tests/conftest.py": _CONFTEST,
        "tests/unit/test_unit.py": test,
    }
    for path, source in files.items():
        target = project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("INFRA_", "APPINFRA_", "_APPINFRA_", "MAKE", "PYTEST_"))
    }
    env |= FIXTURE_WORKERS | {
        "PYTHON": sys.executable,
        "PYTHONPATH": str(REPO),
        "APPINFRA_DEV_PROJECT_ROOT": str(project),
        "APPINFRA_DEV_PKG_NAME": "pkg",
        "APPINFRA_DEV_DOCSTRING_THRESHOLD": "0",
        "APPINFRA_PYTEST_COVERAGE_THRESHOLD": "0",
    }
    return subprocess.run(
        ["bash", str(CHECK_SH)],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.mark.parametrize(
    ("test", "cause"),
    [
        (_FAILING, ["FAILED tests/unit/test_unit.py::test_fails", "boom in the test"]),
        (_BROKEN_IMPORT, ["ERROR tests/unit/test_unit.py", "boom at import"]),
    ],
    ids=["failed-test", "collection-error"],
)
def test_a_failed_check_prints_its_cause(
    tmp_path: Path, test: str, cause: list[str]
) -> None:
    result = _check(tmp_path, test)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    for line in cause:
        assert line in output, output
