# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The waits of a runtime's join()."""

import math
import threading
import time

from appinfra.runtime.core.shutdown import _left  # Private


def test_a_deadline_past_what_a_lock_takes_waits_at_most_that() -> None:
    """A lock refuses a longer timeout: OverflowError, raised out of join()."""
    left = _left(time.monotonic() + 1e10)
    assert left == threading.TIMEOUT_MAX


def test_an_infinite_deadline_is_no_timeout() -> None:
    assert _left(math.inf) is None
