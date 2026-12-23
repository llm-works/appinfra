# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Combine a coverage run's data files in parallel, ahead of pytest-cov's own combine.

A run that measures subprocesses leaves a data file per process, which pytest-cov combines
one by one once the tests are done. Loaded with ``-p pytest_cov_precombine``, this plugin
first combines them in several processes, each into one file, so pytest-cov finds those few.
With few data files it leaves that to pytest-cov, and in a run without pytest-cov it does
nothing. A process that fails leaves its files for pytest-cov.

A measured process killed as it saves may leave a file that cannot be read, of which
pytest-cov could only warn: those are removed.

It also has pytest-cov's reports analyze each file once, not once per report.
"""

from __future__ import annotations

import contextlib
import glob
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

_MAX_PROCESSES = 16
# The files a process must have to be worth starting; a run with too few for two processes is
# left to pytest-cov, which one process would only copy
_FILES_PER_PROCESS = 32
_SUFFIX = "precombine"
# Seconds all processes together get to finish: the failure path, not a wait
_TIMEOUT_S = 60.0

# Combines the files it can read and prints them once saved: only those are deleted, and
# only then. keep: coverage would delete each as it reads it, before the save.
_COMBINE = """\
import os, sys, warnings, coverage
from coverage.exceptions import CoverageException, CoverageWarning

def readable(path):
    if not os.path.isfile(path):  # combine() would raise for it
        return False
    try:
        coverage.CoverageData(path).read()
    except CoverageException:
        return False
    return True

good = [path for path in sys.argv[3:] if readable(path)]
if good:
    cov = coverage.Coverage(data_file=sys.argv[1], config_file=sys.argv[2] or True)
    # A file it cannot read after all, it skips with a warning: then fail, so the
    # parent keeps every file of this share
    with warnings.catch_warnings():
        warnings.simplefilter("error", CoverageWarning)
        cov.combine(data_paths=good, keep=True)
    cov.save()
print("\\n".join(good))
"""


def _remove(paths: list[str]) -> None:
    """Remove each path that is there."""
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


def _start(
    outputs: list[str], shares: list[list[str]], config_file: str
) -> list[subprocess.Popen[str]]:
    """One combine process per output; if one cannot start, those started are killed."""
    # A process coverage measures would leave a data file of its own
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COVERAGE_PROCESS_", "COV_CORE_")) and k != "COVERAGE_FILE"
    }
    procs: list[subprocess.Popen[str]] = []
    try:
        for output, share in zip(outputs, shares, strict=True):
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", _COMBINE, output, config_file, *share],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            )
    except BaseException:
        for proc in procs:
            proc.kill()
            proc.communicate()
        _remove([path for output in outputs for path in (output, output + "-journal")])
        raise
    return procs


def _combined(proc: subprocess.Popen[str], deadline: float) -> list[str] | None:
    """The files *proc* combined; None if it failed or outlived *deadline* (then killed)."""
    # An exited child's output is all there: communicate() would raise once past the deadline
    left = None if proc.poll() is not None else max(0.0, deadline - time.monotonic())
    try:
        out = proc.communicate(timeout=left)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return None
    return out.splitlines() if proc.returncode == 0 else None


def precombine(data_file: str, config_file: str, files: list[str], count: int) -> None:
    """Combine files in count processes, each into ``data_file.precombine.<run>.N``."""
    shares = [files[i::count] for i in range(count)]
    # Per run, so no output is named as an earlier run's, which is only another input here
    run = secrets.token_hex(4)
    outputs = [f"{data_file}.{_SUFFIX}.{run}.{i}" for i in range(count)]
    procs = _start(outputs, shares, config_file)
    deadline = time.monotonic() + _TIMEOUT_S
    for proc, output in zip(procs, outputs, strict=True):
        combined = _combined(proc, deadline)
        # What a failed process wrote goes, and its files stay for pytest-cov
        _remove([output, output + "-journal"] if combined is None else combined)


def _is_cut_short(path: str) -> bool:
    """True if coverage cannot read *path* as the process that saved it was killed: before
    the schema's version was in it, or amid a write, as coverage keeps no journal."""
    uri = f"{Path(path).as_uri()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, timeout=0, uri=True)) as db:
            if db.execute("select 1 from sqlite_master").fetchone() is None:
                return True
            if db.execute("select 1 from coverage_schema").fetchone() is None:
                return True
            # What coverage reads to combine it, no more: it can use one damaged elsewhere
            db.execute("select value from meta where key = 'has_arcs'").fetchall()
            for table in ("file", "context", "line_bits", "arc", "tracer"):
                db.execute(f"select * from {table}").fetchall()
    except sqlite3.DatabaseError as e:
        # On any other error it is gone, combined by now, or no database at all
        return getattr(e, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_CORRUPT
    return False


def _precombine_run(session: pytest.Session) -> None:
    """Pre-combine the run's data files, if pytest-cov measures it and they are many, and
    remove those cut short."""
    if hasattr(session.config, "workerinput"):
        return
    plugin = session.config.pluginmanager.getplugin("_cov")
    controller = getattr(plugin, "cov_controller", None)
    if controller is None:
        options = session.config.option
        off = getattr(options, "no_cov", False)
        if getattr(options, "cov_source", None) and not off:  # asked for, yet not found
            raise RuntimeError("pytest-cov's controller not found")
        return
    config = controller.cov.config
    data_file = os.path.abspath(config.data_file)
    pattern = glob.escape(data_file) + ".*"
    # The controller's own, if flushed (test contexts without xdist), is still open: not
    # get_data(), which would flush and finish it before pytest-cov does
    own = controller.cov._data
    own_file = os.path.abspath(own.data_filename()) if own is not None else None
    files = sorted(
        f
        for f in glob.glob(pattern)
        if not f.endswith("-journal") and os.path.abspath(f) != own_file
    )
    # Half the CPUs, the coverage run's default share
    cpus = max(1, (os.cpu_count() or 1) // 2)
    count = min(cpus, _MAX_PROCESSES, len(files) // _FILES_PER_PROCESS)
    if count > 1:
        config_file = config.config_file if isinstance(config.config_file, str) else ""
        precombine(data_file, config_file, files, count)
    _remove([path for path in files if _is_cut_short(path)])


def _analyze_once(session: pytest.Session) -> None:
    """Let pytest-cov's reports share their analysis of each file."""
    # pytest-cov 7.1 makes a report for the total alone before the one it prints, and coverage
    # analyzes every file for each. This can go once pytest-cov makes only one:
    # https://github.com/pytest-dev/pytest-cov/pull/778
    plugin = session.config.pluginmanager.getplugin("_cov")
    controller = getattr(plugin, "cov_controller", None)
    cov: Any = getattr(controller, "combining_cov", None)
    analyze = getattr(cov, "_analyze", None)
    if analyze is None:  # no coverage run, or a coverage without this private method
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
    """Combine once the tests have run: trylast, so inside pytest-cov's own wrapper.

    A failure here only skips the pre-combine: pytest-cov then combines every file itself.
    """
    result = yield
    try:
        _precombine_run(session)
    except Exception as e:
        session.config.get_terminal_writer().line(f"coverage precombine skipped: {e!r}")
    _analyze_once(session)
    return result
