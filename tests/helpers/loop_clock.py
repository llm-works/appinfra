# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An event loop's clock, held by a test: its timers come due when the test
says, not as real time passes."""

import asyncio
from collections.abc import Callable

import pytest


def hold_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Hold the clock of the running loop where it stands, until the test
    ends.

    Returns:
        A function that moves the clock forward by so many seconds. The
        timers due by then run in the loop's next pass; those due at one
        time, in the order they were scheduled.
    """
    loop = asyncio.get_running_loop()
    now = loop.time()

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(loop, "time", lambda: now)
    return advance
