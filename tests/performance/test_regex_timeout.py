# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Performance tests for regex timeout enforcement."""

import time

import pytest

from appinfra.regex_utils import RegexComplexityError, safe_compile
from tests.helpers.perf import times_under

# Seconds a safe compile-and-match with a timeout, or the rejection of a
# catastrophic pattern, may take: 10 ms
CEILING = 0.01


def _enforcement_overhead(iterations: int) -> tuple[float]:
    """Seconds per compile and match of a safe pattern, timeout enforced."""
    pattern_str = r"^[a-zA-Z0-9_-]+$"
    start = time.monotonic()
    for _ in range(iterations):
        pattern = safe_compile(pattern_str, timeout=1.0)
        pattern.match("test_string_123")
    return ((time.monotonic() - start) / iterations,)


def _rejection_time() -> tuple[float]:
    """Seconds to reject a catastrophic backtracking pattern."""
    start = time.monotonic()
    with pytest.raises(RegexComplexityError):
        safe_compile(r"(a+)+", timeout=0.1)
    return (time.monotonic() - start,)


class TestRegexTimeoutPerformance:
    def test_timeout_enforcement_overhead(self):
        """Measure overhead of timeout enforcement on safe patterns."""
        (per_op,) = times_under(CEILING, lambda: _enforcement_overhead(100))

        print(f"\nRegex timeout overhead: {per_op * 1000:.2f}ms per operation")
        assert per_op < CEILING, (
            f"Timeout enforcement overhead too high: {per_op * 1000:.2f}ms > 10ms"
        )

    def test_complexity_validation_is_fast(self):
        """Verify complexity validation catches malicious patterns instantly."""
        (elapsed,) = times_under(CEILING, _rejection_time)

        print(f"\nComplexity validation time: {elapsed * 1000:.3f}ms")
        assert elapsed < CEILING, (
            f"Complexity validation too slow: {elapsed * 1000:.2f}ms > 10ms"
        )
