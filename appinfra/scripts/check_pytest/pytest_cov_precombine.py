# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Combine a coverage run's data files in parallel, ahead of pytest-cov's own combine.

A run that measures subprocesses leaves a data file per process, which pytest-cov combines
one by one once the tests are done. Loaded with ``-p pytest_cov_precombine``, this plugin
first combines them in several processes, each into one file, so pytest-cov finds those few.
It does nothing in a run without pytest-cov or with few data files. A process that fails
leaves its files for pytest-cov.
"""

from __future__ import annotations

import contextlib
import glob
import os
import subprocess
import sys
from collections.abc import Generator

import pytest

_MAX_PROCESSES = 16
# The files a process must have to be worth starting; a run with too few for two processes is
# left to pytest-cov, which one process would only copy
_FILES_PER_PROCESS = 32
_SUFFIX = "precombine"

# Combines the files it can read and prints them once saved: only those are deleted, and
# only then. keep: coverage would delete each as it reads it, before the save.
_COMBINE = """\
import sys, coverage
from coverage.exceptions import CoverageException

def readable(path):
    try:
        coverage.CoverageData(path, read_only=True).read()
    except CoverageException:
        return False
    return True

good = [path for path in sys.argv[3:] if readable(path)]
if good:
    cov = coverage.Coverage(data_file=sys.argv[1], config_file=sys.argv[2] or True)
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


def precombine(data_file: str, config_file: str, files: list[str], count: int) -> None:
    """Combine files in count processes, each into ``data_file.precombine.N``."""
    shares = [files[i::count] for i in range(count)]
    outputs = [f"{data_file}.{_SUFFIX}.{i}" for i in range(count)]
    procs = _start(outputs, shares, config_file)
    for proc, output in zip(procs, outputs, strict=True):
        combined = proc.communicate()[0].splitlines()
        # What a failed process wrote goes, and its files stay for pytest-cov
        _remove(combined if proc.returncode == 0 else [output, output + "-journal"])


def _precombine_run(session: pytest.Session) -> None:
    """Pre-combine the run's data files, if pytest-cov measures it and they are many."""
    if hasattr(session.config, "workerinput"):
        return
    plugin = session.config.pluginmanager.getplugin("_cov")
    controller = getattr(plugin, "cov_controller", None)
    if controller is None:
        if session.config.getoption("cov_source", None):  # asked for, but not found
            raise RuntimeError("pytest-cov's controller not found")
        return
    config = controller.cov.config
    data_file = os.path.abspath(config.data_file)
    pattern = glob.escape(data_file) + ".*"
    files = sorted(f for f in glob.glob(pattern) if not f.endswith("-journal"))
    cpus = max(1, (os.cpu_count() or 1) // 2)  # half, as the coverage run's own share
    count = min(cpus, _MAX_PROCESSES, len(files) // _FILES_PER_PROCESS)
    if count > 1:
        config_file = config.config_file if isinstance(config.config_file, str) else ""
        precombine(data_file, config_file, files, count)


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
    return result
