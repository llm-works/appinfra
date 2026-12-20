# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for appinfra/scripts/profile_report.py, the report of make test.profile."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

PROFILE_REPORT_PY = (
    Path(__file__).resolve().parents[2] / "appinfra" / "scripts" / "profile_report.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("profile_report", PROFILE_REPORT_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # registered first: dataclasses looks the module up while building the classes
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tp = _load()


def _span(
    start: float, stop: float, nodeid: str = "tests/a.py::t", worker: str = "gw0"
):
    return tp.Span(nodeid, worker, start, stop, "passed")


def _run() -> object:
    """Two workers, launched at 100: one test each, then a long one on gw1."""
    tests = [
        ("tests/a.py::t1", "gw0", 102.2, 103.2, "passed"),
        ("tests/b.py::t2", "gw1", 102.2, 103.0, "failed"),
        ("tests/b.py::t3", "gw1", 103.0, 106.0, "passed"),
    ]
    records = [
        {"event": "configured", "t": 100.5},
        {"event": "collected", "t": 102.0, "worker": "gw0", "tests": 3},
        {"event": "collected", "t": 102.2, "worker": "gw1", "tests": 3},
        *(
            {
                "event": "test",
                "nodeid": n,
                "worker": w,
                "start": s,
                "stop": e,
                "outcome": o,
            }
            for n, w, s, e, o in tests
        ),
        {"event": "loop_end", "t": 106.1},
        {"event": "runtestloop_end", "t": 108.0},
        {"event": "session_end", "t": 108.5},
    ]
    return tp.load([json.dumps(r) for r in records], 100.0, 109.0)


def test_phases_chain_from_launch_to_exit() -> None:
    got = [bound for _, start, end in tp.phases(_run()) for bound in (start, end)]
    assert got == pytest.approx(
        [0, 0.5, 0.5, 2.2, 2.2, 6.0, 6.0, 6.1, 6.1, 8.0, 8.0, 8.5, 8.5, 9.0]
    )


def test_busy_is_the_mean_of_tests_running() -> None:
    tests = [
        _span(0.0, 2.0),
        _span(0.0, 1.0, worker="gw1"),
        _span(1.5, 2.0, worker="gw1"),
    ]
    assert tp.busy(tests, 0.0, 2.0, 1.0) == pytest.approx([2.0, 1.5])


def test_holdups_run_once_at_most_half_the_workers_are_busy() -> None:
    tests = [
        _span(0.0, 1.0, "tests/a.py::short", "gw0"),
        _span(0.0, 1.0, "tests/a.py::short2", "gw1"),
        _span(0.0, 5.0, "tests/a.py::long", "gw2"),
        _span(1.0, 3.0, "tests/a.py::mid", "gw3"),
    ]
    since, late = tp.holdups(tests, 4)
    assert since == 1.0
    assert [span.nodeid for span in late] == ["tests/a.py::long", "tests/a.py::mid"]


def test_render_numbers_every_list() -> None:
    text = tp.render(_run(), tp.Paint(False, None), 10)
    assert "  tests      3       1 failed\n  workers    2\n  test time  4.8s" in text
    longest = text.split("● Longest tests")[1].splitlines()
    assert longest[1].startswith("  1. ") and "tests/b.py::t3" in longest[1]
    assert longest[3].startswith("  3. ") and longest[3].endswith("tests/b.py::t2  ✗")


def test_a_node_id_is_cut_from_the_start_to_fit_the_terminal() -> None:
    nodeid = (
        "tests/integration/runtime/test_process.py::TestStop::test_killed_once_started"
    )
    line = tp._span_line(_run(), tp.Paint(True, 72), _span(0, 1, nodeid), "  1. ")
    plain = tp._ANSI.sub("", line)
    assert len(plain) == 72 - tp._MARGIN
    assert "gw0  …" in plain and plain.endswith("_killed_once_started")
