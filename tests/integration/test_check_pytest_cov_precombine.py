# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check_pytest/pytest_cov_precombine.py combines a run's coverage data files in several
processes, losing none of what they hold, and has the reports share a file's analysis."""

import contextlib
import importlib.util
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from coverage import CoverageData
from coverage.exceptions import CoverageException
from coverage.sqldata import SCHEMA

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


def _number(output: str) -> int:
    """The process number N of an output ``<data>.precombine.<run>.N``."""
    return int(output.rsplit(".", 1)[1])


def _outputs(tmp_path: Path) -> dict[int, Path]:
    """The outputs in *tmp_path*, by process number."""
    return {_number(str(p)): p for p in tmp_path.glob("data.precombine.*.*")}


def test_combines_every_file_into_one_per_process(tmp_path: Path) -> None:
    data_file, source, files = _data_files(tmp_path, 6)

    _load().precombine(data_file, "", files, 2)

    assert sorted(_outputs(tmp_path)) == [0, 1]
    assert len(list(tmp_path.iterdir())) == 2  # the six are gone
    assert _lines(tmp_path, source) == {1, 2, 3, 4, 5, 6}


def test_a_file_it_cannot_read_stays_for_pytest_cov(tmp_path: Path) -> None:
    data_file, source, files = _data_files(tmp_path, 3)
    junk = Path(f"{data_file}.proc3")
    junk.write_bytes(b"not coverage data")

    _load().precombine(data_file, "", [*files, str(junk)], 2)

    assert junk.exists()
    junk.unlink()
    assert _lines(tmp_path, source) == {1, 2, 3}


def test_a_file_the_combine_skips_stays_for_pytest_cov(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_file, source, files = _data_files(tmp_path, 3)
    junk = Path(f"{data_file}.proc3")
    junk.write_bytes(b"not coverage data")
    plugin = _load()
    # Readable when checked, not when combined: a file that changed in between
    monkeypatch.setattr(
        plugin, "_COMBINE", plugin._COMBINE.replace("if readable(path)", "")
    )

    plugin.precombine(data_file, "", [*files, str(junk)], 2)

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


@pytest.fixture
def started() -> Generator[list[subprocess.Popen[str]], None, None]:
    """The processes a test starts, killed and reaped after it, if still running."""
    procs: list[subprocess.Popen[str]] = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def test_a_process_that_never_ends_is_killed_and_its_files_stay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started: list[subprocess.Popen[str]],
) -> None:
    data_file, source, files = _data_files(tmp_path, 4)
    plugin = _load()
    real = subprocess.Popen

    def popen(args: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        hangs = _number(args[3]) == 0
        # Never ends, as far as the test goes; bounded, so an unbounded wait fails the test
        if hangs:
            args = [sys.executable, "-c", "import time; time.sleep(60)"]
        started.append(real(args, **kwargs))
        if not hangs:  # done before its turn: the deadline is past by then
            started[-1].wait(timeout=60)
        return started[-1]

    monkeypatch.setattr(plugin.subprocess, "Popen", popen)
    monkeypatch.setattr(plugin, "_TIMEOUT_S", 0.0)  # its wait is over at once
    plugin.precombine(data_file, "", files, 2)

    assert started[0].poll() == -signal.SIGKILL  # the one that hangs, killed and reaped
    # Only the other's output is left, its inputs combined into it
    assert sorted(_outputs(tmp_path)) == [1]
    assert not any(Path(f).exists() for f in files[1::2])
    assert _lines(tmp_path, source) == {1, 2, 3, 4}


def test_an_earlier_runs_output_loses_no_data(tmp_path: Path) -> None:
    data_file, source, files = _data_files(tmp_path, 6)
    earlier = f"{data_file}.precombine.0123abcd.0"  # from an interrupted run
    leftover = CoverageData(earlier)
    leftover.add_lines({source: [99]})
    leftover.write()

    _load().precombine(data_file, "", [earlier, *files], 2)

    assert _lines(tmp_path, source) == {1, 2, 3, 4, 5, 6, 99}


def test_a_failed_process_loses_no_other_process_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started: list[subprocess.Popen[str]],
) -> None:
    data_file, source, files = _data_files(tmp_path, 12)
    plugin = _load()
    real = subprocess.Popen

    def popen(args: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        # Each process ends before the next starts; process 1 fails, writing nothing
        if _number(args[3]) == 1:
            args = [sys.executable, "-c", "raise SystemExit(1)"]
        started.append(real(args, **kwargs))
        started[-1].wait(timeout=60)
        return started[-1]

    monkeypatch.setattr(plugin.subprocess, "Popen", popen)
    plugin.precombine(data_file, "", files, 12)

    assert [proc.returncode for proc in started].count(1) == 1  # the one that fails
    assert _lines(tmp_path, source) == set(range(1, 13))


def _session(data_file: str, own: CoverageData | None) -> SimpleNamespace:
    """A run measured into *data_file*, *own* the controller's data."""
    cov = SimpleNamespace(
        config=SimpleNamespace(data_file=data_file, config_file=""), _data=own
    )
    controller = SimpleNamespace(cov_controller=SimpleNamespace(cov=cov))
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(getplugin=lambda name: controller)
    )
    return SimpleNamespace(config=config)


def _page_size(path: Path) -> int:
    """The size of the pages of the data file *path*, which sqlite's build decides."""
    with contextlib.closing(sqlite3.connect(path)) as db:
        return int(db.execute("pragma page_size").fetchone()[0])


@pytest.mark.parametrize("cpus", [1, 4])
def test_what_a_process_killed_as_it_saved_left_unreadable_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cpus: int
) -> None:
    """pytest-cov could only warn of it, failing a strict run; with too few files
    to combine here too."""
    data_file, source, files = _data_files(tmp_path, 6)
    names = ("empty", "no_version", "malformed", "junk")
    left = [Path(f"{data_file}.{name}") for name in names]
    empty, no_version, malformed, junk = left
    empty.touch()
    with contextlib.closing(sqlite3.connect(no_version)) as db:
        db.executescript(SCHEMA)  # the version comes after, in a write of its own
    whole = Path(files[0])
    malformed.write_bytes(whole.read_bytes()[: -_page_size(whole)])  # its last page
    with pytest.raises(CoverageException, match="malformed"):
        CoverageData(str(malformed)).read()
    junk.write_bytes(b"not coverage data")
    plugin = _load()
    monkeypatch.setattr(plugin, "_FILES_PER_PROCESS", 1)
    monkeypatch.setattr(plugin.os, "cpu_count", lambda: cpus)

    plugin._precombine_run(_session(data_file, None))

    assert len(_outputs(tmp_path)) == (2 if cpus == 4 else 0)
    # Not one that no kill leaves: pytest-cov warns of it
    assert [path for path in left if path.exists()] == [junk]
    junk.unlink()
    assert _lines(tmp_path, source) == {1, 2, 3, 4, 5, 6}


def _damage(path: Path, page: int) -> None:
    """Overwrite *page* of the data file *path*, counted from 1 as sqlite does."""
    data, size = path.read_bytes(), _page_size(path)
    at = (page - 1) * size
    path.write_bytes(data[:at] + b"\xff" * size + data[at + size :])


def test_a_file_damaged_only_where_coverage_does_not_read_keeps_its_data(
    tmp_path: Path,
) -> None:
    """A long command line in its meta table has pages of its own."""
    data_file, source, files = _data_files(tmp_path, 2)
    damaged = Path(files[0])
    size = _page_size(damaged)
    with contextlib.closing(sqlite3.connect(damaged)) as db, db:
        argv = ("sys_argv", "Q" * (10 * size))
        db.execute("insert or replace into meta values (?, ?)", argv)
    last = damaged.read_bytes().rindex(b"Q") // size + 1
    _damage(damaged, last - 1)  # it names the last, so a read of the row fails

    _load()._precombine_run(_session(data_file, None))

    assert _lines(tmp_path, source) == {1, 2}


def test_a_file_whose_lines_are_malformed_is_removed(tmp_path: Path) -> None:
    """Coverage opens it, and fails as it combines it."""
    data_file, source, files = _data_files(tmp_path, 2)
    with contextlib.closing(sqlite3.connect(files[0])) as db:
        query = "select rootpage from sqlite_master where name = 'line_bits'"
        (page,) = db.execute(query).fetchone()
    _damage(Path(files[0]), page)
    CoverageData(files[0]).read()

    _load()._precombine_run(_session(data_file, None))

    assert _lines(tmp_path, source) == {2}


def test_the_controllers_own_file_stays_for_pytest_cov(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_file, source, files = _data_files(tmp_path, 6)
    # Flushed during the run, as test contexts do without xdist, and still open
    own = CoverageData(f"{data_file}.host.pid1.Xownx")
    own.add_lines({source: [99]})
    own.write()
    plugin = _load()
    monkeypatch.setattr(plugin, "_FILES_PER_PROCESS", 1)
    monkeypatch.setattr(plugin.os, "cpu_count", lambda: 4)  # two processes, anywhere

    plugin._precombine_run(_session(data_file, own))

    assert sorted(_outputs(tmp_path)) == [0, 1]  # the six were combined
    assert Path(own.data_filename()).exists()
    assert _lines(tmp_path, source) == {1, 2, 3, 4, 5, 6, 99}


@pytest.mark.parametrize("no_cov", [True, False])
def test_a_missing_controller_is_reported_unless_coverage_is_off(no_cov: bool) -> None:
    cov = SimpleNamespace(cov_controller=None)  # as pytest-cov leaves it under --no-cov
    option = SimpleNamespace(cov_source=["appinfra"], no_cov=no_cov)
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(getplugin=lambda name: cov),
        option=option,
        getoption=lambda name, default=None: getattr(option, name, default),
    )
    session = SimpleNamespace(config=config)

    if no_cov:
        _load()._precombine_run(session)
    else:
        with pytest.raises(RuntimeError, match="controller not found"):
            _load()._precombine_run(session)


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


def test_reports_of_one_precision_share_a_files_analysis(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest-cov's total and table take --cov-precision, its JSON report the configured one."""
    pythonpath = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", f"{_PLUGIN.parent}{os.pathsep}{pythonpath}")
    # Not measured by the coverage run these tests are in too
    monkeypatch.delenv("COVERAGE_PROCESS_CONFIG", raising=False)
    pytester.makepyfile(mod="a = 1\nif not a:\n    a = 2\nb = a")
    pytester.makepyfile("import mod\n\ndef test_mod():\n    assert mod.b == 1")
    pytester.makeconftest(_COUNTS_ANALYSES)
    reports = ("--cov-report=term", "--cov-report=json", "--cov-precision=1")

    result = pytester.runpytest_subprocess(
        "-p", "pytest_cov_precombine", "--cov=mod", *reports
    )

    result.stdout.fnmatch_lines(
        ["analyzed at precision [[]1, 0[]]", "mod.py *75.0%", "TOTAL *75.0%"]
    )
