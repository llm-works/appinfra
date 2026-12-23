# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
What tasks of each kind, channels and promises cost in memory, bounded, measured with
appinfra.runtime.bench; run with ``-s`` to see the numbers.

A figure per task is the least of a few rounds: within a few bytes, as an allocation
made once (a table growing, by some 130 B per loop task) adds to one round only.
``APPINFRA_RUNTIME_BENCH=full`` runs 100,000 loop tasks, 1,000 thread tasks and 20
process tasks instead of 1,000, 100 and 4.
"""

from __future__ import annotations

import os

from appinfra.runtime import Chan, Promise, Runtime
from appinfra.runtime.bench import bytes_per, loop_cost, process_cost, thread_cost

FULL = os.environ.get("APPINFRA_RUNTIME_BENCH") == "full"
TASKS = 100_000 if FULL else 1_000
THREADS = 1_000 if FULL else 100
PROCESSES = 20 if FULL else 4
# What the runtime may add per parked task over a plain asyncio task: its task,
# the handle, the stop signal, the context the call runs in. macOS measures more
# than Linux
TASK_CEILING = 1024
# The same over a plain thread: Linux measures 0.9 to 1.1 KiB
THREAD_CEILING = 2048
# What a process task's child may hold resident, pages it shares with its
# siblings and the fork server too: about 30 MiB on Linux
PROCESS_CEILING = 256 * 2**20
# What each more process task costs: the private memory of its child, on
# Linux. Forked from a fork server that imported the runtime, about 5 MiB; a
# child that imports its own copy, as one the spawn method starts, about 22
PRIVATE_CEILING = 12 * 2**20
# What a channel only made and closed may cost, as a done signal is: its own
# slots and lock, no containers until it is used
CHAN_CEILING = 400
# What a settled Promise may cost: itself, its channel and the one value kept,
# with no queue for it
PROMISE_CEILING = 600


def test_memory_per_parked_task(rt: Runtime) -> None:
    cost = loop_cost(rt, TASKS)

    print(
        f"\nnet cost of a parked loop task ({TASKS:,}): {cost.net:,.0f} B each: "
        f"asyncio {cost.base:,.0f} B, runtime {cost.runtime:,.0f} B"
    )
    assert cost.runtime <= TASK_CEILING, f"{cost.runtime:,.0f} B per task"


def test_memory_per_parked_thread_task(rt: Runtime) -> None:
    cost = thread_cost(rt, THREADS)

    print(
        f"\nnet cost of a parked thread task ({THREADS:,}): {cost.net:,.0f} B "
        f"each: thread {cost.base:,.0f} B, runtime {cost.runtime:,.0f} B"
    )
    assert cost.runtime <= THREAD_CEILING, f"{cost.runtime:,.0f} B per task"


def test_memory_per_process_task(rt: Runtime) -> None:
    cost = process_cost(rt, PROCESSES)

    rss = cost.resident / 2**20
    print(f"\nresident set of a process task's child: {rss:,.1f} MiB")
    assert 0 < cost.resident <= PROCESS_CEILING, f"{rss:,.1f} MiB per child"
    if cost.private is not None:  # Linux: what each more task costs
        private = cost.private / 2**20
        print(f"private memory of a process task's child: {private:,.1f} MiB")
        assert 0 < cost.private <= PRIVATE_CEILING, f"{private:,.1f} MiB per child"


def test_memory_per_closed_chan() -> None:
    """A Chan(0) made and closed, never sent on: a done signal."""

    def closed() -> list[Chan[None]]:
        chans: list[Chan[None]] = [Chan(0) for _ in range(TASKS)]
        for chan in chans:
            chan.close()
        return chans

    size, _ = bytes_per(closed, TASKS)

    print(f"\na Chan(0) made and closed ({TASKS:,}): {size:,.0f} B each")
    assert size <= CHAN_CEILING, f"{size:,.0f} B per channel"


def test_memory_per_settled_promise() -> None:
    def settled() -> list[Promise[int]]:
        promises: list[Promise[int]] = [Promise() for _ in range(TASKS)]
        for promise in promises:
            promise.settle(1)
        return promises

    size, _ = bytes_per(settled, TASKS)

    print(f"\na settled Promise ({TASKS:,}): {size:,.0f} B each")
    assert size <= PROMISE_CEILING, f"{size:,.0f} B per promise"
