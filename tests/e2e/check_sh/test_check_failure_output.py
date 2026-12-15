# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check.sh without --fail-fast (make check.all) and APPINFRA_DEV_CHECK_INLINE_FAILURES: a
failed check's cause is in the output, not only in its kept log, which a reader of a CI log or
a captured run may not reach. Unset, the summary names only the failed checks and their logs."""

import subprocess
from pathlib import Path

import pytest

from tests.helpers.check_sh import fixture_env, run_check

_CONFTEST = 'pytest_plugins = ["appinfra.pytest_suites"]\n'
_FAILING = 'def test_fails():\n    raise AssertionError("boom in the test")\n'
_BROKEN_IMPORT = 'raise RuntimeError("boom at import")\n'


def _check(
    project: Path, test: str, inline: str | None
) -> subprocess.CompletedProcess[str]:
    """Run check.sh, in its display mode, over a package and one unit test file, with
    APPINFRA_DEV_CHECK_INLINE_FAILURES set to *inline*, or unset if None."""
    files = {
        "pkg/__init__.py": '"""A package for the check."""\n',
        "tests/conftest.py": _CONFTEST,
        "tests/unit/test_unit.py": test,
    }
    for path, source in files.items():
        target = project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    env = fixture_env(project)
    if inline is None:
        env.pop("APPINFRA_DEV_CHECK_INLINE_FAILURES", None)
    else:
        env["APPINFRA_DEV_CHECK_INLINE_FAILURES"] = inline
    return run_check(project, env)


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
    result = _check(tmp_path, test, "true")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    for line in cause:
        assert line in output, output


@pytest.mark.parametrize("inline", [None, "false"], ids=["unset", "false"])
def test_off_a_failed_check_names_only_its_log(
    tmp_path: Path, inline: str | None
) -> None:
    result = _check(tmp_path, _FAILING, inline)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "Full output: .build/check/unit-tests.log" in output, output
    assert "boom in the test" not in output, output
