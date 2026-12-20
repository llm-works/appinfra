# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check_pytest/pytest_cov_precombine.py combines a run's coverage data files in several
processes, losing none of what they hold."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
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


def _data_files(tmp_path: Path, count: int) -> tuple[str, str, list[str]]:
    """The data file's path, the source's, and *count* files each holding one line of it."""
    data_file = str(tmp_path / "data")
    source = str(tmp_path / "mod.py")
    files = []
    for i in range(count):
        data = CoverageData(f"{data_file}.proc{i}")
        data.add_lines({source: [i + 1]})
        data.write()
        files.append(f"{data_file}.proc{i}")
    return data_file, source, files


def _lines(tmp_path: Path, source: str) -> set[int]:
    """The lines of *source* the data files left in *tmp_path* hold."""
    lines: set[int] = set()
    for path in tmp_path.iterdir():
        data = CoverageData(str(path))
        data.read()
        lines |= set(data.lines(source) or [])
    return lines


def test_combines_every_file_into_one_per_process(tmp_path: Path) -> None:
    data_file, source, files = _data_files(tmp_path, 6)

    _load().precombine(data_file, "", files, 2)

    left = sorted(path.name for path in tmp_path.iterdir())
    pid = os.getpid()
    assert left == [f"data.precombine.{pid}.0", f"data.precombine.{pid}.1"]  # six gone
    assert _lines(tmp_path, source) == {1, 2, 3, 4, 5, 6}


def test_a_file_it_cannot_read_stays_for_pytest_cov(tmp_path: Path) -> None:
    data_file, source, files = _data_files(tmp_path, 3)
    junk = Path(f"{data_file}.proc3")
    junk.write_bytes(b"not coverage data")

    _load().precombine(data_file, "", [*files, str(junk)], 2)

    assert junk.exists()
    junk.unlink()
    assert _lines(tmp_path, source) == {1, 2, 3}


def test_a_process_that_cannot_start_leaves_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_file, source, files = _data_files(tmp_path, 6)
    plugin = _load()
    real = subprocess.Popen
    started: list[subprocess.Popen[str]] = []

    def popen(args: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        if started:
            raise OSError("no more processes")
        started.append(real(args, **kwargs))
        return started[0]

    monkeypatch.setattr(plugin.subprocess, "Popen", popen)
    with pytest.raises(OSError, match="no more processes"):
        plugin.precombine(data_file, "", files, 3)

    assert started[0].poll() is not None  # reaped, not left running
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        f"data.proc{i}" for i in range(6)
    ]
    assert _lines(tmp_path, source) == set(range(1, 7))


def test_a_process_that_never_ends_is_killed_and_its_files_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_file, source, files = _data_files(tmp_path, 4)
    plugin = _load()
    real = subprocess.Popen
    started: list[subprocess.Popen[str]] = []

    def popen(args: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        if args[3].endswith(".precombine.0"):  # never ends
            args = [sys.executable, "-c", "import signal; signal.pause()"]
        started.append(real(args, **kwargs))
        return started[-1]

    monkeypatch.setattr(plugin.subprocess, "Popen", popen)
    monkeypatch.setattr(plugin, "_TIMEOUT_S", 0.0)  # its wait is over at once
    plugin.precombine(data_file, "", files, 2)

    assert started[0].poll() is not None  # killed and reaped
    assert not Path(f"{data_file}.precombine.{os.getpid()}.0").exists()
    assert _lines(tmp_path, source) == {1, 2, 3, 4}


def test_a_leftover_output_stays_for_pytest_cov(tmp_path: Path) -> None:
    data_file, source, files = _data_files(tmp_path, 6)
    leftover = CoverageData(f"{data_file}.precombine.0")  # from an interrupted run
    leftover.add_lines({source: [99]})
    leftover.write()

    _load().precombine(data_file, "", [f"{data_file}.precombine.0", *files], 2)

    assert _lines(tmp_path, source) == {1, 2, 3, 4, 5, 6, 99}


def test_a_failed_process_loses_no_other_process_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_file, source, files = _data_files(tmp_path, 12)
    plugin = _load()
    real = subprocess.Popen

    def popen(args: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        # Each process ends before the next starts; process 1 fails, writing nothing
        if args[3].endswith(".precombine.1"):
            args = [sys.executable, "-c", "raise SystemExit(1)"]
        proc = real(args, **kwargs)
        proc.wait(timeout=60)
        return proc

    monkeypatch.setattr(plugin.subprocess, "Popen", popen)
    plugin.precombine(data_file, "", files, 12)

    assert _lines(tmp_path, source) == set(range(1, 13))
