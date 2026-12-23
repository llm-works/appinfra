# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Have pytest-cov's reports analyze each source file once, not once per report.

A workaround for pytest-cov 7.1, which makes a report for the total alone before the one it
prints, and coverage analyzes every file for each. This file can go once pytest-cov makes only
one: https://github.com/pytest-dev/pytest-cov/pull/778

Loaded with ``-p pytest_cov_analyze_once``; in a run without pytest-cov it does nothing.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import pytest


def _analyze_once(session: pytest.Session) -> None:
    """Let the run's coverage reports share their analysis of each file."""
    plugin = session.config.pluginmanager.getplugin("_cov")
    controller = getattr(plugin, "cov_controller", None)
    if controller is None or hasattr(session.config, "workerinput"):
        return  # no coverage run, or a worker, which makes no report
    cov: Any = getattr(controller, "combining_cov", None)
    analyze = getattr(cov, "_analyze", None)
    if analyze is None:  # it is private: each report then analyzes the files itself
        session.config.get_terminal_writer().line(
            "coverage analyses not shared: Coverage._analyze not found"
        )
        return
    analyses: dict[tuple[object, int], object] = {}

    def once(morf: object, *args: object, **kwargs: object) -> object:
        # A report can have a precision of its own; coverage 7.4 passes the file as an object
        # that cannot be a key
        key = (getattr(morf, "filename", morf), cov.config.precision)
        if key not in analyses:
            analyses[key] = analyze(morf, *args, **kwargs)
        return analyses[key]

    cov._analyze = once


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtestloop(session: pytest.Session) -> Generator[None, object, object]:
    """Wrap the analysis once the tests have run: trylast, so before pytest-cov's reports."""
    result = yield
    _analyze_once(session)
    return result
