# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A timeout of math.inf waits as None does: without a bound."""

import math

from appinfra.runtime.chan.deadline import deadline_in, time_left
from appinfra.runtime.chan.waiter import ThreadWaiter


def test_an_infinite_timeout_has_no_deadline() -> None:
    deadline = deadline_in(math.inf)
    assert deadline is None
    assert time_left(deadline) is None


def test_a_thread_waits_an_infinite_timeout_as_none() -> None:
    """A lock refuses math.inf: OverflowError, raised out of every wait."""
    waiter = ThreadWaiter()
    waiter.wake()
    assert waiter.wait(math.inf)
