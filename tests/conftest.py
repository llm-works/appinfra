# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Pytest configuration and shared fixtures.

This module provides central pytest configuration, custom markers,
and shared fixtures for the infra test suite.
"""

import logging

# What multiprocessing imports lazily as a process first starts, imported before
# any test runs: coverage >= 7.13.3 can drop a module from sys.modules while
# another thread imports it, failing that import with a KeyError
# (https://github.com/coveragepy/coveragepy/issues/2247)
import multiprocessing.forkserver  # noqa: F401
import multiprocessing.popen_forkserver  # noqa: F401
import multiprocessing.popen_spawn_posix  # noqa: F401
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Generator
from pathlib import Path

import pytest

from tests.helpers.child_coverage import for_children
from tests.helpers.pg.probe import (
    PG_SKIP_REASON,
    PG_STATUS_KEY,
    REQUIRE_PG_MARKER,
    ensure_test_database,
    probe,
    resolve_pgserver_endpoint,
)

# =============================================================================
# Plugin Registration
# =============================================================================

# Register integration test fixtures and appinfra testing utilities
pytest_plugins = [
    "appinfra.pytest_suites",
    "appinfra.testing",
    # Registered here, before any test module imports it, so pytest can
    # rewrite its asserts
    "appinfra.db.pg.testing",
    "pytester",
    "tests.fixtures.pg_integration",
    "tests.fixtures.sqlite_integration",
    "tests.fixtures.logging",
    "tests.fixtures.yaml_files",
]

# Tests of check.sh and the tooling only it runs (its pytest plugins, its warning policy, the
# test-health report) are collected only with APPINFRA_TEST_CHECK_SH=1, which one CI job,
# Check (no DB), sets. They are expensive for what a local run catches: most run check.sh
# itself, or pytest in a subprocess. Set it locally after a change to check.sh or that tooling.
_CHECK_SH_TESTS = [
    "e2e/check_sh",
    "integration/test_check_pytest_cov_analyze_once.py",
    "integration/test_check_pytest_cov_precombine.py",
    "integration/test_check_pytest_exit_warnings.py",
    "integration/test_check_pytest_hang.py",
    "integration/test_check_pytest_profile.py",
    "integration/test_check_suites.py",
    "integration/test_suite_health.py",
    "integration/test_suite_behavior.py",
    "unit/test_check_pytest_gc_freeze.py",
    "unit/test_check_suite_health.py",
    "unit/test_suite_health_leaks.py",
    "unit/test_suite_behavior.py",
    "unit/test_check_warnings.py",
    "unit/test_profile_report.py",
]
collect_ignore = (
    [] if os.environ.get("APPINFRA_TEST_CHECK_SH") == "1" else _CHECK_SH_TESTS
)


# =============================================================================
# Fake clock, or real time with --real-clock
# =============================================================================


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add --real-clock: the fake clock only speeds tests up, and this checks it."""
    parser.addoption(
        "--real-clock",
        action="store_true",
        help="run the tests that take fake_clock on real time: the fixture patches nothing",
    )


class _RealClock:
    """fake_clock under --real-clock: real time, and patch() puts nothing on a fake clock."""

    def monotonic(self) -> float:
        """The real monotonic time."""
        return time.monotonic()

    def time(self) -> float:
        """The real wall-clock time."""
        return time.time()

    def sleep(self, secs: float) -> None:
        """Really sleep."""
        time.sleep(secs)

    def patch(self, *modules: str) -> None:
        """Leave the modules on real time."""


@pytest.fixture
def fake_clock(request: pytest.FixtureRequest) -> Generator[object, None, None]:
    """appinfra.testing's fake_clock, or a stand-in on real time under --real-clock."""
    # Imported here: imported at the top, the plugin would load before pytest registers it
    # from pytest_plugins and could not have its asserts rewritten
    from appinfra.testing import FakeClock

    if request.config.getoption("--real-clock"):
        yield _RealClock()
    else:
        with FakeClock() as clock:
            yield clock


# =============================================================================
# Functions marked on_io run on the runtime's I/O thread
# =============================================================================

# Read as appinfra.runtime is imported: no module imported above does that. Only
# calls in this process are checked: a process task's child records its own,
# and no test reads them
os.environ["_APPINFRA_RT_CHECK_ON_IO"] = "1"


@pytest.fixture(autouse=True)
def _runs_on_io() -> Generator[None, None, None]:
    """Fail a test in which a function marked on_io ran off the runtime's I/O thread."""
    from appinfra.runtime.chan import waiter

    assert waiter.CHECKS_ON_IO, "set after appinfra.runtime was imported"
    waiter.OFF_IO.clear()
    yield
    off = list(waiter.OFF_IO)
    waiter.OFF_IO.clear()
    assert not off, f"ran off the runtime's I/O thread: {off}"


# =============================================================================
# Pytest Configuration
# =============================================================================


def pytest_configure(config):
    """Probe PG availability once per session.

    Custom markers are registered declaratively in pyproject.toml under
    [tool.pytest.ini_options].markers. The `asyncio` marker is registered
    by the pytest-asyncio plugin itself.
    """
    # One-shot PG reachability probe. Stashed so pytest_collection_modifyitems
    # and the pg_available fixture read the same result.
    host, port = resolve_pgserver_endpoint()
    # Mirror the CI container, which exports INFRA_PGSERVER_HOST for every
    # test. Config applies INFRA_* overrides on load and raises on a path the
    # yaml does not declare, so a test loading a minimal yaml without
    # clean_env fails here the same way it fails in CI. The value is the host
    # the suite resolved anyway, so DB-backed tests are unaffected.
    os.environ.setdefault("INFRA_PGSERVER_HOST", host)
    available = probe(host, port)
    if available and not hasattr(config, "workerinput"):
        # Once, before any xdist worker starts: a test that connects to the
        # test database without creating it then depends on no other test.
        # Without it no PG test can pass: one reason, not each test's error
        error = ensure_test_database()
        if error is not None:
            pytest.exit(f"PG test database not created: {error}", returncode=1)
    config.stash[PG_STATUS_KEY] = {
        "host": host,
        "port": port,
        "available": available,
    }
    if not available:
        # One-line notice so the developer can see which endpoint failed when
        # PG-dependent tests start skipping with the sentinel reason.
        print(
            f"PG probe: {host}:{port} unreachable; PG-dependent tests will skip",
            file=sys.stderr,
        )


@pytest.hookimpl(trylast=True)  # after pytest-cov's, which starts coverage in a worker
def pytest_sessionstart() -> None:
    """Shorten the end of each process the tests start in a run with coverage."""
    # Set by coverage's subprocess patch (pyproject.toml), for the processes to read
    settings = os.environ.get("COVERAGE_PROCESS_CONFIG")
    if settings is not None:
        os.environ["COVERAGE_PROCESS_CONFIG"] = for_children(settings)


# =============================================================================
# Shared Fixtures
# =============================================================================


@pytest.fixture
def uvicorn_loggers() -> Generator[None, None, None]:
    """uvicorn's loggers with no handlers yet; put back after the test."""
    names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    loggers = [logging.getLogger(n) for n in names]
    before = [(lg.handlers, lg.propagate, lg.disabled, lg.level) for lg in loggers]
    for lg in loggers:
        lg.handlers, lg.propagate = [], True
    yield
    for lg, (handlers, propagate, disabled, level) in zip(loggers, before, strict=True):
        lg.handlers, lg.propagate, lg.disabled = handlers, propagate, disabled
        lg.setLevel(level)


@pytest.fixture
def clean_env():
    """Clear INFRA_* environment variables for isolated config tests.

    Tests loading Config from minimal yaml files with `enable_env_overrides=True`
    fail on an INFRA_* override for a path the yaml does not declare, with
    UndeclaredConfigPathError: INFRA_PGSERVER_HOST, which the CI test container
    and pytest_configure set while the yaml has no pgserver section, or any
    override a developer exported. Use this fixture to isolate such tests.
    """
    original_env = os.environ.copy()
    for key in list(os.environ.keys()):
        if key.startswith("INFRA_"):
            del os.environ[key]
    yield
    os.environ.clear()
    os.environ.update(original_env)


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """
    Provide a temporary directory that is cleaned up after the test.

    Yields:
        Path: Temporary directory path
    """
    temp_path = Path(tempfile.mkdtemp(prefix="infra-test-", dir="/tmp"))
    try:
        yield temp_path
    finally:
        shutil.rmtree(temp_path, ignore_errors=True)


@pytest.fixture
def temp_file(temp_dir: Path) -> Generator[Path, None, None]:
    """
    Provide a temporary file in a temporary directory.

    Args:
        temp_dir: Temporary directory fixture

    Yields:
        Path: Temporary file path
    """
    temp_file_path = temp_dir / "test_file.txt"
    temp_file_path.touch()
    yield temp_file_path


@pytest.fixture
def sample_config_dict() -> dict:
    """
    Provide a sample configuration dictionary for testing.

    Returns:
        dict: Sample configuration
    """
    return {
        "app": {
            "name": "test_app",
            "version": "1.0.0",
            "debug": True,
        },
        "database": {
            "host": "localhost",
            "port": 5432,
            "name": "test_db",
        },
        "logging": {
            "level": "debug",
            "format": "%(message)s",
        },
    }


# =============================================================================
# Test Collection Hooks
# =============================================================================


def pytest_collection_modifyitems(config, items):
    """
    Apply skip conditions (suite markers: appinfra/pytest_suites.py).

    Args:
        config: Pytest config object
        items: List of collected test items
    """
    # Skip @pytest.mark.require_pg tests with the uniform sentinel reason when
    # PG is unreachable. The terminal-summary banner consolidates them.
    status = config.stash.get(PG_STATUS_KEY, None)
    if status and not status["available"]:
        skip_marker = pytest.mark.skip(reason=PG_SKIP_REASON)
        for item in items:
            if any(m.name == REQUIRE_PG_MARKER for m in item.iter_markers()):
                item.add_marker(skip_marker)


# =============================================================================
# Output Control Hooks
# =============================================================================


def pytest_report_teststatus(report, config):
    """
    Suppress dots and progress output for cleaner test runs.

    When verbosity is low (quiet mode), this hook returns empty strings
    for the test status characters, hiding the dots/F/E/s characters and
    progress percentages while keeping the final summary.

    Args:
        report: Test report object
        config: Pytest config object

    Returns:
        tuple: (outcome, letter, verbose_word) or None
    """
    # Only suppress output in quiet mode (-q or -qq) and only for the main test execution
    if config.option.verbose < 0 and report.when == "call":
        # Return empty letter to suppress dots/progress
        return report.outcome, "", ""
    # Default behavior for normal/verbose modes
    return None
