# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the benchmarks share: the performance tests and integration/mem_bench."""

import os
import sys
from collections.abc import Callable

# How many tasks of each kind the runtime's benchmarks run: few, as a check that fits
# make check, or many with APPINFRA_RUNTIME_BENCH=full
FULL = os.environ.get("APPINFRA_RUNTIME_BENCH") == "full"
TASKS = 100_000 if FULL else 1_000  # on the event loop
THREADS = 1_000 if FULL else 100
PROCESSES = 20 if FULL else 4

# Share of a wall-clock rate floor enforced on macOS: its CI runners measure rates
# well under Linux runners on the same code; the full floor applies on Linux
RATE_SHARE = 0.5 if sys.platform == "darwin" else 1.0

# Attempts a rate measurement gets to clear its floor
ATTEMPTS = 3


def rates_over(
    floor: float, measure: Callable[[], tuple[float, ...]]
) -> tuple[float, ...]:
    """The rates *measure* returns, measured again while one is at or under
    *floor*, up to ATTEMPTS times in all; the last attempt's otherwise.

    A shared runner's noise only ever slows a run: a preempted attempt measures
    low, a clean one measures the code. A regression slows every attempt, so it
    still fails all of them.
    """
    for _ in range(ATTEMPTS - 1):
        rates = measure()
        if min(rates) > floor:
            return rates
    return measure()


def times_under(
    ceiling: float, measure: Callable[[], tuple[float, ...]]
) -> tuple[float, ...]:
    """The times *measure* returns, measured again while one is at or over
    *ceiling*, up to ATTEMPTS times in all; the last attempt's otherwise.
    rates_over(), for a time that must stay short."""
    for _ in range(ATTEMPTS - 1):
        times = measure()
        if max(times) < ceiling:
            return times
    return measure()
