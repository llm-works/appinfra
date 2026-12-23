# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What an idle async service costs over a plain asyncio task, bounded: run
``scripts/runtime_bench.py`` for this and its rates, beside the task kinds'."""

from __future__ import annotations

from appinfra.log import Logger
from appinfra.runtime import Runtime
from appinfra.service.bench import service_cost

# Few, for make check: the Services' own cost, spread over them, reads about
# 100 B more than over thousands
SERVICES = 200
# What a service may add over a plain asyncio task: its runtime task, the
# gate it was held at, its readiness, lifecycle and the manager's entry.
# About 2.8 KiB on Linux with CPython 3.12, 3.1 KiB with 3.14, at this count
CEILING = 4096


def test_memory_per_idle_service(rt: Runtime, lg: Logger) -> None:
    cost = service_cost(rt, lg, SERVICES)
    print(f"\nan idle service ({SERVICES:,}): {cost.runtime:,.0f} B over a plain task")
    assert cost.runtime <= CEILING, f"{cost.runtime:,.0f} B per service"
