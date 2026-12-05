# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Service benchmark: the memory an idle async service costs over a plain asyncio task.

Rates, idle CPU and channel round trips are appinfra.runtime's, measured by its own
performance tests; scripts/runtime_bench.py prints them for services too. Run with
``make test.perf.v`` to see the numbers.

By default the benchmark runs 1,000 services, as a regression check that fits
``make check``. ``APPINFRA_SERVICE_BENCH=full`` runs 100,000.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Runtime
from appinfra.service import Services
from appinfra.service.bench import STOP_TIMEOUT, service_cost

SERVICES = 100_000 if os.environ.get("APPINFRA_SERVICE_BENCH") == "full" else 1_000
# What the framework may add per idle service over a plain asyncio task: the runtime
# task it runs as (bounded at 1 KiB by test_runtime_bench.py), the manager's record,
# token and names, its share of the tables holding them, the coroutine of its
# lifecycle (lifecycle.run_async), which runs setup(), run() and teardown() as one
# task, and the run's child spawner. About 2,050 B on Linux, measured alone (runs vary
# by about 130 B); the rest for macOS and the tables other tests in this process have
# grown
CEILING = 2560
LG = MagicMock()


@pytest.fixture
def tasks() -> Iterator[Runtime]:
    tasks = Runtime(LG)
    tasks.start()
    yield tasks
    tasks.shutdown(timeout=60.0)


@pytest.fixture
def services() -> Iterator[Services]:
    """Services on a runtime of their own, apart from the plain tasks'."""
    with (
        Runtime(LG) as rt,
        Services(LG, rt, on=rt, stop_timeout=STOP_TIMEOUT) as services,
    ):
        yield services


def test_memory_per_idle_service(tasks: Runtime, services: Services) -> None:
    """Only the framework's part of the net cost is bounded: asyncio's part
    varies with the Python version."""
    cost = service_cost(tasks, services, LG, SERVICES)

    print(
        f"\nnet cost of an idle service on the loop ({SERVICES:,}): "
        f"{cost.net:,.0f} B each: asyncio {cost.asyncio:,.0f} B, "
        f"framework {cost.framework:,.0f} B"
    )
    assert cost.framework <= CEILING, f"{cost.framework:,.0f} B per service"
