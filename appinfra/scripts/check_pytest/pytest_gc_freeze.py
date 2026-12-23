# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Keep the collected tests and their results out of the garbage collector's reach.

A pytest process that has collected a large suite holds hundreds of thousands of objects (items,
marks, fixture definitions, test modules), and every full collection walks them all: those
Python triggers during the run, pytest's own when the session ends, and those during interpreter
shutdown. Each pytest-xdist worker holds the whole tree, so all of them pay at the same time.
gc.freeze() after collection moves these objects where the collector does not look; objects
made later, the tests' garbage included, are collected as before.

The process that started the workers collects no tests, but holds the results of all of them
while pytest-cov makes its report. It freezes once the tests have run.

A frozen object is never collected. One in a reference cycle that only becomes garbage at exit,
such as a module global holding an open file, is not finalized there, so pytest_exit_warnings
does not see its ResourceWarning; one freed by reference counting is finalized as before.

check.sh loads it with ``-p pytest_gc_freeze`` into every test run but the performance one.
Like pytest_hang, it imports nothing from appinfra.
"""

from __future__ import annotations

import gc
from collections.abc import Generator

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """Freeze every object tracked so far."""
    gc.freeze()


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtestloop(session: pytest.Session) -> Generator[None, object, object]:
    """Freeze the results the workers sent: trylast, so inside pytest-cov's own wrapper.

    A process that ran the tests itself does not: it still has their garbage to collect.
    """
    result = yield
    # pytest-xdist's plugin in the process that started the workers
    if session.config.pluginmanager.hasplugin("dsession"):
        gc.freeze()
    return result
