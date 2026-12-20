# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Keep the collected tests out of the garbage collector's reach.

A pytest process that has collected a large suite holds hundreds of thousands of objects (items,
marks, fixture definitions, test modules), and every full collection walks them all: those
Python triggers during the run, pytest's own when the session ends, and those during interpreter
shutdown. Each pytest-xdist worker holds the whole tree, so all of them pay at the same time.
gc.freeze() after collection moves these objects where the collector does not look; objects
made later, the tests' garbage included, are collected as before.

A frozen object is never collected. One in a reference cycle that only becomes garbage at exit,
such as a module global holding an open file, is not finalized there, so pytest_exit_warnings
does not see its ResourceWarning; one freed by reference counting is finalized as before.

check.sh loads it with ``-p pytest_gc_freeze`` into every test run but the performance one.
Like pytest_hang, it imports nothing from appinfra.
"""

from __future__ import annotations

import gc

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """Freeze every object tracked so far."""
    gc.freeze()
