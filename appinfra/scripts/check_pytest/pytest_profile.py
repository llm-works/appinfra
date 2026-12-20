# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Record when each test ran and when the run passed its milestones, for make test.profile.

With APPINFRA_PYTEST_PROFILE_FILE set, the main process (the pytest-xdist controller, when the
run has workers) writes one JSON object per line to that file, each with an ``event`` and a
wall-clock time ``t`` or a test's ``start`` and ``stop``:

    {"event": "collected", "t": 1797733060.1, "worker": "gw3", "tests": 9714}
    {"event": "test", "nodeid": "tests/unit/test_x.py::test_a", "worker": "gw3",
     "start": 1797733061.2, "stop": 1797733061.3, "outcome": "passed"}
    {"event": "loop_end", "t": 1797733075.0}

profile_report.py reads it. Like pytest_hang, it imports nothing from appinfra.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Generator
from typing import IO, Any

import pytest

ENV_VAR = "APPINFRA_PYTEST_PROFILE_FILE"


def pytest_configure(config: pytest.Config) -> None:
    """Start recording in the main process when the variable names a file."""
    path = os.environ.get(ENV_VAR)
    if not path or hasattr(config, "workerinput"):
        return
    recorder = _Recorder(open(path, "a", encoding="utf-8"))  # noqa: SIM115 - closed at unconfigure
    config.pluginmanager.register(recorder, "appinfra_profile")
    config.pluginmanager.register(_Outer(recorder), "appinfra_profile_outer")
    # The workers xdist starts (auto already resolved to a count), 0 without xdist
    recorder.event(
        "configured", workers=getattr(config.option, "numprocesses", None) or 0
    )


class _Recorder:
    """Writes the events; its wrappers run innermost, next to the hooks they time."""

    def __init__(self, out: IO[str]) -> None:
        self._out = out
        self._starts: dict[tuple[str, str], float] = {}
        self._failed: set[tuple[str, str]] = set()
        self._logstarts: dict[str, float] = {}

    def event(self, name: str, **fields: Any) -> None:
        """Write one event, timed now unless the fields carry their own times."""
        record = {"event": name, **fields}
        record.setdefault("t", time.time())
        self._out.write(json.dumps(record) + "\n")
        self._out.flush()

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node: Any, ids: list[str]) -> None:
        """A worker has collected."""
        self.event("collected", worker=node.gateway.id, tests=len(ids))

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """This process has collected: a run without workers."""
        self.event("collected", worker="main", tests=len(session.items))

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        """A test is starting: its start, for a crash before any of its reports."""
        self._logstarts[nodeid] = time.time()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Join a test's setup, call and teardown into one span, written at its teardown."""
        node = getattr(report, "node", None)
        key = (report.nodeid, node.gateway.id if node is not None else "main")
        # A test that crashed its worker gets one report from pytest-xdist instead of the rest:
        # when "???" and no times (0), so its span ends when that report arrives and, after a
        # crash in setup, starts when the worker said the test began
        crashed = report.when == "???"
        stop = time.time() if crashed else report.stop
        logstart = self._logstarts.get(report.nodeid, stop)
        self._starts.setdefault(key, logstart if crashed else report.start)
        if report.failed:
            self._failed.add(key)
        if report.when != "teardown" and not crashed:
            return
        failed = key in self._failed
        self._failed.discard(key)
        self._logstarts.pop(report.nodeid, None)
        self.event(
            "test",
            nodeid=key[0],
            worker=key[1],
            start=self._starts.pop(key),
            stop=stop,
            outcome="failed" if failed else "passed",
        )

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_runtestloop(
        self, session: pytest.Session
    ) -> Generator[None, object, object]:
        """The tests have run, and every worker has said so."""
        try:
            return (yield)
        finally:
            self.event("loop_end")

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_sessionfinish(self) -> Generator[None, None, None]:
        """The session has finished; pytest-xdist has stopped its workers."""
        try:
            return (yield)
        finally:
            self.event("session_end")

    def pytest_unconfigure(self) -> None:
        """Stop recording."""
        self.event("unconfigured")
        self._out.close()


class _Outer:
    """Wrappers that run outermost, around those of other plugins."""

    def __init__(self, recorder: _Recorder) -> None:
        self._recorder = recorder

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtestloop(
        self, session: pytest.Session
    ) -> Generator[None, object, object]:
        """Every plugin wrapping the loop has finished its work after it (a coverage report)."""
        try:
            return (yield)
        finally:
            self._recorder.event("runtestloop_end")
