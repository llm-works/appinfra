# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every performance test shares."""

from __future__ import annotations

import gc
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def frozen_heap() -> Iterator[None]:
    """Keep the objects alive before the test out of the garbage collector's reach."""
    # A collection walks every tracked object, pytest's and earlier tests' included:
    # about 30 ms each in this process. What a test measures does not change:
    # tracemalloc counts allocations, not what gc walks. No collection first: it
    # would cost the same 30 ms, and garbage frozen with the rest is never measured
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()
