# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every memory test shares: a heap the collector need not walk, and a runtime."""

from __future__ import annotations

import gc
from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import Runtime
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config


@pytest.fixture(autouse=True)
def frozen_heap(request: pytest.FixtureRequest) -> Iterator[None]:
    """Keep the objects alive before the test out of the garbage collector's reach."""
    # make check froze them for good: an unfreeze would undo that
    if request.config.pluginmanager.hasplugin("pytest_gc_freeze"):
        yield
        return
    # Each measurement collects twice, and a collection walks every tracked object,
    # those of all collected tests included: 0.15 s in a run of every suite. What is
    # measured does not change: tracemalloc counts allocations, not what gc walks. No
    # collection first: it would cost the same, and garbage frozen with the rest is
    # never measured
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()


@pytest.fixture
def lg() -> Logger:
    """A real logger: a runtime carries it into each child, which a mock cannot be."""
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    """A running runtime, stopped as the test ends."""
    with Runtime(lg, local_config()) as runtime:
        yield runtime
