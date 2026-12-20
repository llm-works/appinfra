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

import glob
import os
import subprocess
import sys
from collections.abc import Generator

import pytest

# Fewer files than this are left to pytest-cov: starting the processes costs more
_MIN_FILES = 64
_MAX_PROCESSES = 16
# The files a process must have to be worth starting
_FILES_PER_PROCESS = 32
_SUFFIX = "precombine"

# keep: the files are deleted here, and only once their process has saved what it combined
_COMBINE = """\
import sys, coverage
cov = coverage.Coverage(data_file=sys.argv[1], config_file=sys.argv[2] or True)
cov.combine(data_paths=sys.argv[3:], keep=True)
cov.save()
"""


def precombine(data_file: str, config_file: str, files: list[str], count: int) -> None:
    """Combine files in count processes, each into ``data_file.precombine.N``."""
    # A process coverage measures would leave a data file of its own
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COVERAGE_PROCESS_", "COV_CORE_")) and k != "COVERAGE_FILE"
    }
    shares = [files[i::count] for i in range(count)]
    outputs = [f"{data_file}.{_SUFFIX}.{i}" for i in range(count)]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _COMBINE, output, config_file, *share],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for output, share in zip(outputs, shares, strict=True)
    ]
    for proc, output, share in zip(procs, outputs, shares, strict=True):
        # What a failed process wrote goes, and its files stay for pytest-cov
        for path in share if proc.wait() == 0 else glob.glob(glob.escape(output) + "*"):
            os.remove(path)


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtestloop(session: pytest.Session) -> Generator[None, object, object]:
    """Combine once the tests have run: trylast, so inside pytest-cov's own wrapper."""
    result = yield
    plugin = session.config.pluginmanager.getplugin("_cov")
    controller = getattr(plugin, "cov_controller", None)
    if controller is None or hasattr(session.config, "workerinput"):
        return result
    config = controller.cov.config
    data_file = os.path.abspath(config.data_file)
    files = sorted(glob.glob(glob.escape(data_file) + ".*"))
    count = min(os.cpu_count() or 1, _MAX_PROCESSES, len(files) // _FILES_PER_PROCESS)
    if len(files) >= _MIN_FILES and count > 1:
        config_file = config.config_file if isinstance(config.config_file, str) else ""
        precombine(data_file, config_file, files, count)
    return result
