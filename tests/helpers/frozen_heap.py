# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the tests that measure share: a heap the garbage collector need not walk."""

from __future__ import annotations

import gc
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def frozen_heap(request: pytest.FixtureRequest) -> Iterator[None]:
    """Keep the objects alive before the test out of the garbage collector's reach.

    A conftest that imports it applies it to every test under its directory.
    """
    # make check froze them for good: an unfreeze would undo that
    if request.config.pluginmanager.hasplugin("pytest_gc_freeze"):
        yield
        return
    # A full collection walks every tracked object, those of all collected tests included:
    # about 30 ms with the performance suite, 0.15 s with every suite. One that falls into
    # 5 ms of measured work makes its rate six times too low, and a memory measurement
    # collects twice itself. The memory measured does not change: tracemalloc counts
    # allocations, not what gc walks. No collection first: it would cost the same, and
    # garbage frozen with the rest is never measured
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()
