# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What every memory test shares: a heap the collector need not walk, and a runtime."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import Runtime
from tests.helpers.frozen_heap import frozen_heap  # noqa: F401  (autouse here)
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config


@pytest.fixture
def lg() -> Logger:
    """A real logger: a runtime carries it into each child, which a mock cannot be."""
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    """A running runtime, stopped as the test ends."""
    with Runtime(lg, local_config()) as runtime:
        yield runtime
