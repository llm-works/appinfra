# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Performance tests for logging throughput."""

import io
import logging
import time
from collections.abc import Callable

from appinfra.log import Logger, LoggingBuilder
from appinfra.time import delta_str
from tests.helpers.perf import RATE_SHARE, rates_over

ITERATIONS = 1000


def _throughput(log: Callable[[int], None]) -> tuple[float]:
    """Messages per second, over ITERATIONS calls of *log*(i)."""
    start = time.monotonic()
    for i in range(ITERATIONS):
        log(i)
    return (ITERATIONS / (time.monotonic() - start),)


def _logger_to(handler: logging.Handler) -> Logger:
    """An info-level logger writing to *handler*."""
    logger = LoggingBuilder("perf_test").with_level("info").build()
    logger.addHandler(handler)
    return logger


def _report(what: str, throughput: float) -> None:
    """Print *what*'s throughput, and the time per message it means."""
    print(
        f"\n{what}: {throughput:,.0f} messages/sec "
        f"({delta_str(1 / throughput)} per message)"
    )


class TestLoggingThroughput:
    def test_logging_overhead_with_varied_messages(self):
        """Measure pure logging overhead without I/O, with varied messages."""
        # NullHandler: no I/O overhead
        logger = _logger_to(logging.NullHandler())
        messages = [
            "User login successful",
            "Database query executed",
            "Cache hit for key",
            "Request processed",
            "Task completed",
        ]

        def log(i: int) -> None:
            logger.info(
                messages[i % len(messages)],
                extra={
                    "iteration": i,
                    "user_id": i % 100,
                    "duration_ms": (i % 500) + 10,
                    "status": "success" if i % 3 == 0 else "pending",
                    "endpoint": f"/api/v1/resource/{i % 10}",
                },
            )

        # At least 25,000 messages/sec with no I/O; lowered from 50,000 for CI
        # environments with constrained resources
        floor = 25_000 * RATE_SHARE
        (throughput,) = rates_over(floor, lambda: _throughput(log))

        _report("Logging overhead (no I/O)", throughput)
        assert throughput > floor, (
            f"Logging overhead too high: {throughput:,.0f} msg/sec < {floor:,.0f}"
        )

    def test_structured_logging_to_string(self):
        """Measure structured logging rendering to string (not console I/O)."""
        # StringIO: measures formatting, not I/O
        handler = logging.StreamHandler(io.StringIO())
        handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        logger = _logger_to(handler)

        def log(i: int) -> None:
            logger.info(
                f"Processing request {i} for user {i % 100}",
                extra={
                    "request_id": f"req-{i}",
                    "user_id": i % 100,
                    "endpoint": f"/api/resource/{i % 10}",
                    "duration_ms": (i % 500) + 10,
                },
            )

        # At least 10,000 messages/sec: 100 µs per message
        floor = 10_000 * RATE_SHARE
        (throughput,) = rates_over(floor, lambda: _throughput(log))

        _report("Structured logging (to string)", throughput)
        assert throughput > floor, (
            f"Formatting throughput too low: {throughput:,.0f} msg/sec < {floor:,.0f}"
        )

    def test_json_logging_to_string(self):
        """Measure JSON logging throughput (production pattern)."""
        from appinfra.log.builder.json import JSONFormatter

        # StringIO: serialization only, no I/O
        handler = logging.StreamHandler(io.StringIO())
        handler.setFormatter(JSONFormatter(pretty_print=False))
        logger = _logger_to(handler)

        def log(i: int) -> None:
            logger.info(
                f"API request processed for user {i % 100}",
                extra={
                    "request_id": f"req-{i}",
                    "user_id": i % 100,
                    "method": "POST" if i % 3 == 0 else "GET",
                    "endpoint": f"/api/v1/users/{i % 50}/orders",
                    "duration_ms": (i % 500) + 10,
                    "status_code": 200 if i % 10 != 0 else 404,
                    "metadata": {
                        "ip": f"192.168.1.{i % 255}",
                        "user_agent": "Mozilla/5.0",
                        "tags": ["api", "orders", f"tenant-{i % 5}"],
                        "session_id": f"sess-{i % 20}",
                    },
                },
            )

        # At least 10,000 JSON messages/sec
        floor = 10_000 * RATE_SHARE
        (throughput,) = rates_over(floor, lambda: _throughput(log))

        _report("JSON logging (to string)", throughput)
        assert throughput > floor, (
            f"JSON logging too slow: {throughput:,.0f} msg/sec < {floor:,.0f}"
        )
