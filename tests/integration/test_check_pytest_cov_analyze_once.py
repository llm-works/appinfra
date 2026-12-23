# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check_pytest/pytest_cov_analyze_once.py has pytest-cov's reports share a file's analysis."""

import importlib.util
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "appinfra" / "scripts"
_PLUGIN = _SCRIPTS / "check_pytest" / "pytest_cov_analyze_once.py"

_COUNTS_ANALYSES = """
import coverage

precisions = []
analyze = coverage.Coverage._analyze

def counting(self, *args, **kwargs):
    precisions.append(self.config.precision)
    return analyze(self, *args, **kwargs)

coverage.Coverage._analyze = counting

def pytest_terminal_summary(terminalreporter):
    terminalreporter.line(f"analyzed at precision {precisions}")
"""


def _load() -> ModuleType:
    """The plugin, which is no part of the package."""
    spec = importlib.util.spec_from_file_location("pytest_cov_analyze_once", _PLUGIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reports_of_one_precision_share_a_files_analysis(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest-cov's total and table take --cov-precision, its JSON report the configured one."""
    pythonpath = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", f"{_PLUGIN.parent}{os.pathsep}{pythonpath}")
    # Apart from the coverage run these tests are in too: not measured by it, and its data files
    # left alone, as pytest-cov erases those at COVERAGE_FILE when it starts
    monkeypatch.delenv("COVERAGE_PROCESS_CONFIG", raising=False)
    monkeypatch.delenv("COVERAGE_FILE", raising=False)
    pytester.makepyfile(mod="a = 1\nif not a:\n    a = 2\nb = a")
    pytester.makepyfile("import mod\n\ndef test_mod():\n    assert mod.b == 1")
    pytester.makeconftest(_COUNTS_ANALYSES)
    reports = ("--cov-report=term", "--cov-report=json", "--cov-precision=1")

    result = pytester.runpytest_subprocess(
        "-p", "pytest_cov_analyze_once", "--cov=mod", *reports
    )

    result.stdout.fnmatch_lines(
        ["analyzed at precision [[]1, 0[]]", "mod.py *75.0%", "TOTAL *75.0%"]
    )


@pytest.mark.parametrize("measured", [True, False])
def test_a_coverage_without_the_private_method_is_reported(measured: bool) -> None:
    """Its reports analyze the files themselves; a run without coverage makes none."""
    controller = SimpleNamespace(combining_cov=SimpleNamespace()) if measured else None
    config = MagicMock(spec=["pluginmanager", "get_terminal_writer"])  # no worker's
    config.pluginmanager.getplugin.return_value = SimpleNamespace(
        cov_controller=controller
    )

    _load()._analyze_once(SimpleNamespace(config=config))

    lines = [call.args[0] for call in config.get_terminal_writer().line.mock_calls]
    told = ["coverage analyses not shared: Coverage._analyze not found"]
    assert lines == (told if measured else [])
