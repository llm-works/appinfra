# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""test_profile.sh (make test.profile): the runs it is asked for, their worker cap, and
APPINFRA_PYTEST_ARGS as the shell parses it."""

from pathlib import Path

from tests.helpers.check_sh import REPO, fixture_env, run_script

TEST_PROFILE_SH = REPO / "appinfra" / "scripts" / "test_profile.sh"

_CONFTEST = '"""Suites."""\n\npytest_plugins = ["appinfra.pytest_suites"]\n'

_UNIT = (
    '"""Unit tests."""\n\n\ndef test_fast():\n    """Passes."""\n\n\n'
    'def test_slow():\n    """Passes."""\n'
)

_INTEGRATION = '"""Integration tests."""\n\n\ndef test_slow():\n    """Passes."""\n'


def test_runs_named_suites_on_capped_workers(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text('"""A package for the profile."""\n')
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(_CONFTEST)
    for suite, text in (("unit", _UNIT), ("integration", _INTEGRATION)):
        (tmp_path / "tests" / suite).mkdir()
        (tmp_path / "tests" / suite / f"test_{suite}.py").write_text(text)
    # Two workers a run unless capped; the -k expression holds a space, so it is one argument
    # only if parsed as the shell parses it; it leaves integration no tests (pytest exit 5)
    env = fixture_env(
        tmp_path,
        APPINFRA_PYTEST_CHECK_WORKERS="2",
        APPINFRA_PYTEST_ARGS='-k "not slow"',
    )
    result = run_script(
        TEST_PROFILE_SH, tmp_path, env, "-c", "1", "unit", "integration", "e2e"
    )
    out = result.stdout
    assert result.returncode == 0, out + result.stderr
    unit, integration = out.split("Suite: integration")
    assert "\n  tests      1\n" in unit and "\n  workers    1\n" in unit
    assert "no tests ran" in integration
    assert "Suite: e2e: no tests" in integration
    assert "Suite: security" not in out and "Coverage:" not in out  # not named
