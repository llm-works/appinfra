# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check_pytest/pytest_cov_precombine.py combines a run's coverage data files in several
processes, losing none of what they hold."""

import importlib.util
from pathlib import Path
from types import ModuleType

from coverage import CoverageData

_PLUGIN = (
    Path(__file__).resolve().parents[2]
    / "appinfra"
    / "scripts"
    / "check_pytest"
    / "pytest_cov_precombine.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pytest_cov_precombine", _PLUGIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_combines_every_file_into_one_per_process(tmp_path: Path) -> None:
    data_file = str(tmp_path / "data")
    source = str(tmp_path / "mod.py")
    files = []
    for i in range(6):
        data = CoverageData(f"{data_file}.proc{i}")
        data.add_lines({source: [i + 1]})
        data.write()
        files.append(f"{data_file}.proc{i}")

    _load().precombine(data_file, "", files, 2)

    left = sorted(path.name for path in tmp_path.iterdir())
    assert left == ["data.precombine.0", "data.precombine.1"]  # the six are gone
    lines: set[int] = set()
    for name in left:
        combined = CoverageData(str(tmp_path / name))
        combined.read()
        lines |= set(combined.lines(source) or [])
    assert lines == {1, 2, 3, 4, 5, 6}
